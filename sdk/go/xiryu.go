// Package xiryu runs one serial plan per parent test.
package xiryu

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"testing"
	"time"
)

type Service interface {
	Reset() error
	Step(string) (bool, error)
	Snapshot() any
}

func Serve(input io.Reader, output io.Writer, service Service) error {
	dec, enc := json.NewDecoder(input), json.NewEncoder(output)
	for {
		var r struct{ Op, Action string }
		if err := dec.Decode(&r); err == io.EOF {
			return nil
		} else if err != nil {
			return err
		}
		reply := map[string]any{}
		switch r.Op {
		case "handshake":
			reply["protocol"] = "xiryu-stdio/v1"
		case "reset":
			if err := service.Reset(); err != nil {
				return err
			}
			reply["state"] = service.Snapshot()
		case "step":
			applied, err := service.Step(r.Action)
			if err != nil {
				return err
			}
			if applied {
				reply["outcome"] = "applied"
			} else {
				reply["outcome"] = "rejected"
			}
			reply["state"] = service.Snapshot()
		default:
			return fmt.Errorf("unsupported request")
		}
		if err := enc.Encode(reply); err != nil {
			return err
		}
	}
}

type Result struct{ Status, Message string }
type Report struct {
	Status string
	Cases  map[string]Result
}

func Run(t *testing.T, bridge, config string, driver ...string) {
	t.Helper()
	python := os.Getenv("XIRYU_PYTHON")
	if python == "" {
		python = "python3"
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if deadline, ok := t.Deadline(); ok {
		var stop context.CancelFunc
		ctx, stop = context.WithDeadline(ctx, deadline.Add(-time.Second))
		defer stop()
	}
	invoke := func(op string, dst any, args ...string) {
		cmd := exec.CommandContext(ctx, python, append([]string{bridge, op, config}, args...)...)
		cmd.Cancel = func() error { return cmd.Process.Signal(os.Interrupt) }
		cmd.WaitDelay = 4 * time.Second
		cmd.Stderr = os.Stderr
		out, err := cmd.Output()
		if err != nil {
			t.Fatalf("xiryu bridge: %v", err)
		}
		if err = json.Unmarshal(out, dst); err != nil {
			t.Fatal(err)
		}
	}
	var ids []string
	invoke("list", &ids)
	var report Report
	attempted := false
	for _, id := range ids {
		t.Run(id, func(t *testing.T) {
			if report.Cases == nil {
				if attempted {
					t.Skip("NOT_RUN: bridge failed")
				}
				attempted = true
				invoke("run", &report, driver...)
			}
			row := report.Cases[id]
			switch row.Status {
			case "PASS":
			case "NOT_RUN":
				t.Skip(row.Message)
			default:
				t.Errorf("%s", row.Message)
			}
		})
	}
	if report.Cases != nil && report.Status != "CONFORMS" && !t.Failed() {
		t.Errorf("whole plan: %s", report.Status)
	}
}
