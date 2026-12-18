package vpn

import (
	"context"
	"errors"
	"net/netip"
	"testing"

	"github.com/qdm12/gluetun/internal/constants"
	"github.com/qdm12/gluetun/internal/egress"
	"github.com/qdm12/gluetun/internal/egress/verify"
	"github.com/qdm12/gluetun/internal/loopstate"
	transportpkg "github.com/qdm12/gluetun/internal/vpn/transport"
)

type fakeEgressVerifier struct {
	results []egress.Verification
	errs    []error
	calls   int
}

func (f *fakeEgressVerifier) Verify(_ context.Context,
	_ verify.Request,
) (egress.Verification, error) {
	index := f.calls
	f.calls++
	if index < len(f.errs) && f.errs[index] != nil {
		return egress.Verification{}, f.errs[index]
	}
	if index < len(f.results) {
		return f.results[index], nil
	}
	return egress.Verification{}, errors.New("no verification scripted")
}

func Test_ladderDriver_VerifyEgress_RetriesUntilVerified(t *testing.T) {
	t.Parallel()

	address := netip.MustParseAddr("203.0.113.7")
	verifier := &fakeEgressVerifier{results: []egress.Verification{
		{Verified: false},
		{Verified: true, IP: address},
	}}
	driver := &ladderDriver{loop: &Loop{egress: verifier}}

	ip, err := driver.VerifyEgress(t.Context())
	if err != nil {
		t.Fatalf("verifying egress: %v", err)
	}
	if ip != address {
		t.Fatalf("ip = %s, want %s", ip, address)
	}
	if verifier.calls != 2 {
		t.Fatalf("calls = %d, want 2", verifier.calls)
	}
	if driver.lastVerified.IsZero() {
		t.Fatal("lastVerified is zero")
	}
}

func Test_ladderDriver_Health_RefreshesVerification(t *testing.T) {
	t.Parallel()

	address := netip.MustParseAddr("203.0.113.7")
	verifier := &fakeEgressVerifier{results: []egress.Verification{
		{Verified: true, IP: address},
		{Verified: false},
	}}
	driver := &ladderDriver{loop: &Loop{
		statusManager: loopstate.New(constants.Running, nil, nil, nil, nil),
		egress:        verifier,
	}}

	health, err := driver.Health(t.Context(), transportpkg.WireGuard,
		transportpkg.Target{})
	if err != nil {
		t.Fatalf("health: %v", err)
	}
	if health.Status != string(constants.Running) {
		t.Fatalf("status = %q, want %q", health.Status, constants.Running)
	}
	if health.HandshakeAt.IsZero() {
		t.Fatal("handshake time is zero after a verified egress")
	}
	if !health.DNSReachable {
		t.Fatal("DNS should be reachable after a verified egress")
	}
	first := health.HandshakeAt

	// A failed verification must not renew the handshake timestamp so the
	// watchdog can eventually repair a tunnel that truly stops passing traffic.
	health, err = driver.Health(t.Context(), transportpkg.WireGuard,
		transportpkg.Target{})
	if err != nil {
		t.Fatalf("health: %v", err)
	}
	if !health.HandshakeAt.Equal(first) {
		t.Fatalf("handshake moved on a failed verification: %s -> %s",
			first, health.HandshakeAt)
	}
	if verifier.calls != 2 {
		t.Fatalf("calls = %d, want 2", verifier.calls)
	}
}

func Test_ladderDriver_VerifyEgress_FailsAfterRetries(t *testing.T) {
	t.Parallel()

	verifier := &fakeEgressVerifier{results: []egress.Verification{
		{Verified: false},
		{Verified: false},
		{Verified: false},
	}}
	driver := &ladderDriver{loop: &Loop{egress: verifier}}

	_, err := driver.VerifyEgress(t.Context())
	if err == nil {
		t.Fatal("expected an error")
	}
	if verifier.calls != 10 {
		t.Fatalf("calls = %d, want 10", verifier.calls)
	}
}
