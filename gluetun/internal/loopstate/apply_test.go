package loopstate

import (
	"context"
	"testing"

	"github.com/qdm12/gluetun/internal/constants"
	"github.com/qdm12/gluetun/internal/models"
)

func TestApplyStatus_RunningFromCrashedDoesNotBlock(t *testing.T) {
	start := make(chan struct{})
	running := make(chan models.LoopStatus)
	stop := make(chan struct{})
	stopped := make(chan struct{})
	state := New(constants.Crashed, start, running, stop, stopped)

	outcome, err := state.ApplyStatus(context.Background(), constants.Running)
	if err != nil {
		t.Fatalf("ApplyStatus error: %v", err)
	}
	if outcome != "already crashed" {
		t.Fatalf("outcome = %q, want already crashed", outcome)
	}
}

func TestApplyStatus_RunningFromStoppedStartsTheLoop(t *testing.T) {
	start := make(chan struct{})
	running := make(chan models.LoopStatus)
	stop := make(chan struct{})
	stopped := make(chan struct{})
	state := New(constants.Stopped, start, running, stop, stopped)

	go func() {
		<-start
		running <- constants.Running
	}()

	outcome, err := state.ApplyStatus(context.Background(), constants.Running)
	if err != nil {
		t.Fatalf("ApplyStatus error: %v", err)
	}
	if outcome != constants.Running.String() {
		t.Fatalf("outcome = %q, want %q", outcome, constants.Running)
	}
}
