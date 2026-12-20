package xiryu_test

import (
	"github.com/CAPHTECH/xiryu/sdk/go"
	"os"
	"testing"
)

func TestPayment(t *testing.T) {
	cfg := os.Getenv("XIRYU_SUITE")
	if cfg == "" {
		cfg = "../contracts/payment.json"
	}
	xiryu.Run(t, "../bridge.py", cfg, "go", "run", "./cmd/payment")
}
