/// Actor-isolated system under test driven by the xiryu stdio bridge.
///
/// Reentrancy: `serve(_:)` invokes `reset()` or `step(_:)` and then `snapshot()`
/// as two separate actor hops. That pair is atomic when `serve(_:)` is the sole
/// caller of the actor instance (the standard stdio driver model). If external
/// code mutates the same actor concurrently between those awaits, the emitted
/// snapshot can observe interleaved state.
///
/// Error contract: returning `false` from `step(_:)` records a business refusal
/// (`outcome: "rejected"`) with the post-step `snapshot()`. Throwing from
/// `reset()`, `step(_:)`, or `snapshot()` fails closed: no reply line is written
/// for the failed request and the error propagates out of `serve(_:)`.
public protocol Service: Actor {
    associatedtype State: Encodable & Sendable
    func reset() async throws
    func step(_ action: String) async throws -> Bool
    func snapshot() async throws -> State
}

/// Failure reported by `serve(_:)` or `Plan` verification.
public struct Failure: Error, CustomStringConvertible, Sendable {
    public let description: String
    public init(_ message: String) { description = message }
}
