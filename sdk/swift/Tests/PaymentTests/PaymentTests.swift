import Foundation
import Testing
import XiryuTesting

private let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    .deletingLastPathComponent().deletingLastPathComponent()
private let plan = Plan(
    bridge: root.appendingPathComponent("../bridge.py").path,
    config: ProcessInfo.processInfo.environment["XIRYU_SUITE"] ??
        root.appendingPathComponent("../contracts/payment.json").path,
    driver: [root.appendingPathComponent(".build/debug/PaymentDriver").path]
)

@Test(arguments: plan.ids)
func payment(_ id: String) async throws {
    try await plan.check(id)
}
