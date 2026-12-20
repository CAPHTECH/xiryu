export function payment(limit = 2) {
  let state, risk, authorized, retries;

  return {
    reset() {
      state = "received";
      risk = authorized = false;
      retries = 0;
    },

    step(action) {
      switch (state) {
        case "received":
          if (action !== "submit_payment") return "rejected";
          state = "fraud_screening";
          break;
        case "fraud_screening":
          if (action !== "dispatch_async_checks") return "rejected";
          state = "gateway_retry";
          break;
        case "gateway_retry":
          if (action === "pass_fraud_check") risk = true;
          else if (action === "receive_auth_webhook") authorized = true;
          else if (action === "retry_gateway_timeout" && retries < limit) retries++;
          else if (action === "complete_authorization" && risk && authorized) state = "auth_webhook_ok";
          else return "rejected";
          break;
        case "auth_webhook_ok":
          if (action !== "enqueue_settlement") return "rejected";
          state = "settlement_queued";
          break;
        case "settlement_queued":
          if (action !== "settle_capture") return "rejected";
          state = "settled";
          break;
        default:
          return "rejected";
      }
      return "applied";
    },

    snapshot() {
      return { state, risk_passed: risk, gateway_authed: authorized, auth_retries: retries };
    },
  };
}
