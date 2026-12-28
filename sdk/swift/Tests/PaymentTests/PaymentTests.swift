import Foundation
import Testing
import XiryuTesting

private let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    .deletingLastPathComponent().deletingLastPathComponent()
private let driverPath: String = {
    if let override = ProcessInfo.processInfo.environment["XIRYU_DRIVER"], !override.isEmpty {
        return override
    }
    return root.appendingPathComponent(".build/debug/PaymentDriver").path
}()
private let plan = Plan(
    bridge: root.appendingPathComponent("../bridge.py").path,
    config: ProcessInfo.processInfo.environment["XIRYU_SUITE"] ??
        root.appendingPathComponent("../contracts/payment.json").path,
    driver: [driverPath]
)

@Test(arguments: plan.ids)
func payment(_ id: String) async throws {
    try await plan.check(id)
}
