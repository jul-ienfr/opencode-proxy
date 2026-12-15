package state

import (
	"context"
	"reflect"

	"github.com/qdm12/gluetun/internal/configuration/settings"
	"github.com/qdm12/gluetun/internal/constants"
)

func (s *State) GetSettings() (vpn settings.VPN) {
	s.settingsMu.RLock()
	vpn = s.vpn.Copy()
	s.settingsMu.RUnlock()
	return vpn
}

func (s *State) SetSettings(ctx context.Context, vpn settings.VPN) (
	outcome string,
) {
	s.settingsMu.Lock()
	settingsUnchanged := reflect.DeepEqual(s.vpn, vpn)
	if settingsUnchanged {
		s.settingsMu.Unlock()
		return "settings left unchanged"
	}
	s.vpn = vpn
	s.settingsMu.Unlock()
	// A crashed loop may be in its bounded retry cycle, but it may also be
	// parked: its goroutine returned to Run's top-level start wait, or the
	// retry timer already expired. Merely storing the settings then changes
	// nothing forever (observed on all six stations: PUT accepted, public_ip
	// empty, status stuck at crashed). Ask the loop to start again, in a
	// goroutine so this synchronous settings call never blocks on the tunnel
	// handshake. ApplyStatus itself is non-blocking from Crashed when no
	// goroutine is waiting on start, and returns immediately in that case.
	if s.statusApplier.GetStatus() == constants.Crashed {
		go func() {
			_, _ = s.statusApplier.ApplyStatus(ctx, constants.Running)
		}()
		return "settings updated; crashed loop retrying"
	}
	_, _ = s.statusApplier.ApplyStatus(ctx, constants.Stopped)
	outcome, _ = s.statusApplier.ApplyStatus(ctx, constants.Running)
	return outcome
}
