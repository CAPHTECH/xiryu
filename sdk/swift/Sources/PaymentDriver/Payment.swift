import Foundation
import XiryuTesting

actor Payment: Service {
    struct State: Codable, Sendable {
        var state = "received"
        var auth_retries = 0
        var risk_passed = false
        var gateway_authed = false
    }

    private var current = State()
    private let limit = Int(ProcessInfo.processInfo.environment["PAYMENT_LIMIT"] ?? "2") ?? 2

    func reset() { current = State() }
    func snapshot() -> State { current }
    func step(_ action: String) async -> Bool {
        await Task.yield()
        switch (current.state, action) {
        case ("received", "submit_payment"): current.state = "fraud_screening"
        case ("fraud_screening", "dispatch_async_checks"): current.state = "gateway_retry"
        case ("gateway_retry", "retry_gateway_timeout") where current.auth_retries < limit:
            current.auth_retries += 1
        default: return false
        }
        return true
    }
}

@main struct Driver {
    static func main() async throws { try await serve(Payment()) }
}
