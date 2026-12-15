package vpn

import (
	"context"
	"time"

	"github.com/qdm12/gluetun/internal/constants"
	"github.com/qdm12/gluetun/internal/constants/vpn"
	"github.com/qdm12/gluetun/internal/models"
	"github.com/qdm12/log"
)

func (l *Loop) Run(ctx context.Context, done chan<- struct{}) {
	defer close(done)

	select {
	case <-l.start:
	case <-ctx.Done():
		return
	}

	for ctx.Err() == nil {
		settings := l.state.GetSettings()

		if l.shouldRunLadder(settings) {
			l.runLadder(ctx, settings)
			continue
		}

		providerConf := l.providers.Get(settings.Provider.Name)

		portForwarder := getPortForwarder(providerConf, l.providers,
			*settings.Provider.PortForwarding.Provider)

		var vpnRunner interface {
			Run(ctx context.Context, waitError chan<- error, tunnelReady chan<- struct{})
		}
		var vpnInterface string
		var connection models.Connection
		var err error
		subLogger := l.logger.New(log.SetComponent(settings.Type))
		switch settings.Type {
		case vpn.AmneziaWg:
			vpnInterface = settings.AmneziaWg.Wireguard.Interface
			vpnRunner, connection, err = setupAmneziaWg(ctx, l.netLinker, l.fw,
				providerConf, settings, l.ipv6SupportLevel, subLogger)
		case vpn.OpenVPN:
			vpnInterface = settings.OpenVPN.Interface
			vpnRunner, connection, err = setupOpenVPN(ctx, l.fw,
				l.openvpnConf, providerConf, settings, l.ipv6SupportLevel, l.cmder, subLogger)
		case vpn.Wireguard:
			vpnInterface = settings.Wireguard.Interface
			vpnRunner, connection, err = setupWireguard(ctx, l.netLinker, l.fw,
				providerConf, settings, l.ipv6SupportLevel, subLogger)
		default:
			panic("vpn type not implemented: " + settings.Type)
		}
		if err != nil {
			l.crashed(ctx, err)
			continue
		}
		tunnelUpData := tunnelUpData{
			upCommand: *settings.UpCommand,
			pmtud: tunnelUpPMTUDData{
				enabled:   settings.Type != vpn.Wireguard || *settings.Wireguard.MTU == 0,
				vpnType:   settings.Type,
				network:   connection.Protocol,
				icmpAddrs: settings.PMTUD.ICMPAddresses,
				tcpAddrs:  settings.PMTUD.TCPAddresses,
			},
			serverIP:       connection.IP,
			serverName:     connection.ServerName,
			canPortForward: connection.PortForward,
			portForwarder:  portForwarder,
			vpnIntf:        vpnInterface,
			username:       settings.Provider.PortForwarding.Username,
			password:       settings.Provider.PortForwarding.Password,
		}

		vpnCtx, vpnCancel := context.WithCancel(context.Background())
		waitError := make(chan error)
		tunnelReady := make(chan struct{})

		go vpnRunner.Run(vpnCtx, waitError, tunnelReady)

		if err := l.waitForError(ctx, waitError); err != nil {
			vpnCancel()
			l.crashed(ctx, err)
			continue
		}

		l.backoffTime = defaultBackoffTime
		l.signalOrSetStatus(constants.Running)

		stayHere := true
		for stayHere {
			select {
			case <-tunnelReady:
				go l.onTunnelUp(vpnCtx, ctx, settings, tunnelUpData) //nolint:gosec
			case <-ctx.Done():
				l.cleanup()
				vpnCancel()
				<-waitError
				close(waitError)
				return
			case <-l.stop:
				l.userTrigger = true
				l.logger.Info("stopping")
				l.cleanup()
				vpnCancel()
				// [local fork 2026-12-10] Attente BORNEE : un runner WireGuard
				// userspace qui ne rend pas la main laissait la boucle bloquee
				// ici, avant meme l'ack — la station restait `stopping` a vie.
				select {
				case <-waitError:
				case <-time.After(10 * time.Second):
					l.logger.Warn("VPN runner did not exit within 10s — continuing")
				case <-ctx.Done():
					return
				}
				// do not close waitError or the waitError
				// select case will trigger
				// [local fork 2026-12-10] Ack d'arrêt BORNE : `l.stopped` peut
				// n'avoir aucun consommateur (PUT /v1/vpn/settings qui a expire
				// cote client). L'envoi bloquant figeait la boucle en
				// `stopping` a vie : plus aucun `start`, plus aucun reglage
				// applique, alors que le tunnel continuait de porter du trafic.
				select {
				case l.stopped <- struct{}{}:
				case <-time.After(5 * time.Second):
					l.logger.Warn("stop ack not consumed within 5s — loop continues")
				case <-ctx.Done():
					return
				}
			case <-l.start:
				l.userTrigger = true
				l.logger.Info("starting")
				stayHere = false
			case err := <-waitError: // unexpected error
				l.statusManager.Lock() // prevent SetStatus from running in parallel

				l.cleanup()
				vpnCancel()
				l.statusManager.SetStatus(constants.Crashed)
				l.logAndWait(ctx, err)
				stayHere = false

				l.statusManager.Unlock()
			}
		}
		vpnCancel()
	}
}
