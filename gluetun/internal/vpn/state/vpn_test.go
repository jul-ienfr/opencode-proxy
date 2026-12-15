package state

import (
	"context"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/qdm12/gluetun/internal/configuration/settings"
	"github.com/qdm12/gluetun/internal/constants"
	"github.com/qdm12/gluetun/internal/models"
)

type fakeStatusApplier struct {
	mu     sync.Mutex
	status models.LoopStatus
	calls  int
}

func (f *fakeStatusApplier) ApplyStatus(_ context.Context,
	_ models.LoopStatus,
) (outcome string, err error) {
	f.mu.Lock()
	f.calls++
	f.mu.Unlock()
	return constants.Running.String(), nil
}

func (f *fakeStatusApplier) callCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.calls
}

func (f *fakeStatusApplier) GetStatus() models.LoopStatus {
	return f.status
}

func TestSetSettings_CrashedLoopUpdatesAndRetries(t *testing.T) {
	applier := &fakeStatusApplier{status: constants.Crashed}
	state := New(applier, settings.VPN{})

	outcome := state.SetSettings(context.Background(),
		settings.VPN{Type: "wireguard"})

	if !strings.Contains(outcome, "crashed") {
		t.Fatalf("outcome = %q, want a crashed-loop notice", outcome)
	}
	if state.vpn.Type != "wireguard" {
		t.Fatalf("settings type = %q, want wireguard", state.vpn.Type)
	}
	// The retry runs in a goroutine: wait briefly for it to be issued instead
	// of assuming the synchronous call already made it.
	deadline := time.Now().Add(2 * time.Second)
	for applier.callCount() == 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if applier.callCount() == 0 {
		t.Fatal("ApplyStatus was never called for a crashed loop: " +
			"new settings would be stored forever on a parked loop")
	}
}

func TestSetSettings_RunningLoopStillRestarts(t *testing.T) {
	applier := &fakeStatusApplier{status: constants.Running}
	state := New(applier, settings.VPN{})

	outcome := state.SetSettings(context.Background(),
		settings.VPN{Type: "openvpn"})

	if applier.calls != 2 {
		t.Fatalf("ApplyStatus calls = %d, want 2 (stop then start)",
			applier.calls)
	}
	if outcome != constants.Running.String() {
		t.Fatalf("outcome = %q, want %q", outcome, constants.Running)
	}
}

func TestSetSettings_UnchangedIsANoop(t *testing.T) {
	applier := &fakeStatusApplier{status: constants.Running}
	state := New(applier, settings.VPN{Type: "wireguard"})

	outcome := state.SetSettings(context.Background(),
		settings.VPN{Type: "wireguard"})

	if outcome != "settings left unchanged" {
		t.Fatalf("outcome = %q, want settings left unchanged", outcome)
	}
	if applier.calls != 0 {
		t.Fatalf("ApplyStatus calls = %d, want 0", applier.calls)
	}
}
