package storage

import (
	"testing"

	"github.com/qdm12/gluetun/internal/configuration/settings"
	"github.com/qdm12/gluetun/internal/constants/vpn"
	"github.com/qdm12/gluetun/internal/models"
)

// Test_filterServer_pinned_hostname_ignores_location_filters locks the
// guarantee that a pinned hostname is exclusive: a stale country from a
// previous target (SERVER_COUNTRIES or a settings PUT that only changes the
// hostname) must not exclude the pinned server. Without it the VPN loop
// crashes on "no server found" and the station stays down.
func Test_filterServer_pinned_hostname_ignores_location_filters(t *testing.T) {
	t.Parallel()

	boolean := func(value bool) *bool { return &value }

	newSelection := func() settings.ServerSelection {
		return settings.ServerSelection{
			VPN:             vpn.Wireguard,
			Countries:       []string{"Guatemala"},
			Regions:         []string{"Region"},
			Cities:          []string{"City"},
			ISPs:            []string{"ISP"},
			Categories:      []string{"Category"},
			Hostnames:       []string{"mx141.nordvpn.com"},
			MultiHopOnly:    boolean(false),
			FreeOnly:        boolean(false),
			StreamOnly:      boolean(false),
			OwnedOnly:       boolean(false),
			PortForwardOnly: boolean(false),
			SecureCoreOnly:  boolean(false),
			TorOnly:         boolean(false),
		}
	}

	server := models.Server{
		Hostname:   "mx141.nordvpn.com",
		Country:    "Mexico",
		Region:     "OtherRegion",
		City:       "OtherCity",
		ISP:        "OtherISP",
		Categories: []string{"OtherCategory"},
		VPN:        vpn.Wireguard,
	}

	testCases := map[string]struct {
		hostnames    []string
		wantFiltered bool
	}{
		"pinned hostname ignores stale location filters": {
			hostnames:    []string{"mx141.nordvpn.com"},
			wantFiltered: false,
		},
		"without pinned hostname the country still filters": {
			hostnames:    nil,
			wantFiltered: true,
		},
	}

	for name, testCase := range testCases {
		t.Run(name, func(t *testing.T) {
			t.Parallel()

			selection := newSelection()
			selection.Hostnames = testCase.hostnames

			filtered := filterServer(server, selection)
			if filtered != testCase.wantFiltered {
				t.Fatalf("filtered=%v, want %v", filtered, testCase.wantFiltered)
			}
		})
	}
}
