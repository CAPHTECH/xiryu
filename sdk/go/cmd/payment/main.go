package main

import (
	"github.com/CAPHTECH/xiryu/sdk/go"
	"log"
	"os"
)

type payment struct {
	state          string
	retries, limit int
}

func (p *payment) Reset() error { p.state = "received"; p.retries = 0; return nil }
func (p *payment) Step(action string) (bool, error) {
	switch {
	case action == "submit_payment" && p.state == "received":
		p.state = "fraud_screening"
	case action == "dispatch_async_checks" && p.state == "fraud_screening":
		p.state = "gateway_retry"
	case action == "retry_gateway_timeout" && p.state == "gateway_retry" && p.retries < p.limit:
		p.retries++
	default:
		return false, nil
	}
	return true, nil
}
func (p *payment) Snapshot() any {
	return map[string]any{"state": p.state, "risk_passed": false, "gateway_authed": false, "auth_retries": p.retries}
}
func main() {
	p := &payment{limit: 2}
	if os.Getenv("PAYMENT_LIMIT") == "1" {
		p.limit = 1
	}
	if err := xiryu.Serve(os.Stdin, os.Stdout, p); err != nil {
		log.Fatal(err)
	}
}
