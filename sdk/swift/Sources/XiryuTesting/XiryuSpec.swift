import Foundation

// Internal boundary specifications for `XiryuTesting` (BoDD Phase A).
// Concrete implementations live in `XiryuImpl.swift` and must satisfy every
// signature and contract documented below.

/// Line-oriented stdio transport Port used by `serve(_:io:)`.
///
/// `readLine()` returns the next line stripped of trailing `\n` or `\r\n`, or
/// `nil` on EOF. `writeLine(_:)` receives one UTF-8 JSON reply terminated by a
/// single LF byte (`0x0A`).
protocol LineIO: Sendable {
    func readLine() async -> String?
    func writeLine(_ data: Data) async throws
}

/// Subprocess execution Port used by `Plan`.
///
/// `list(arguments:)` runs synchronously during `Plan.init` and returns the
/// bridge's stdout JSON array of case IDs. `run(arguments:)` runs
/// asynchronously, honors cooperative task cancellation, reaps any spawned
/// child process before returning or throwing, and returns the bridge's stdout
/// JSON report.
protocol BridgeRunner: Sendable {
    func list(arguments: [String]) throws -> Data
    func run(arguments: [String]) async throws -> Data
}

/// Single case entry inside a normalized `PlanReport`.
struct PlanCaseResult: Decodable, Sendable {
    let status: String
    let message: String
}

/// Normalized report returned by `bridge.py run`.
struct PlanReport: Decodable, Sendable {
    let status: String
    let cases: [String: PlanCaseResult]
}

// MARK: - Implementation Contracts (implemented in XiryuImpl.swift)
//
// 1. `func resolvePythonExecutable(environment: [String: String]) -> String`
//    - Returns `environment["XIRYU_PYTHON"]` when present and non-empty
//      (`!value.isEmpty`).
//    - Falls back to `"python3"` when the key is missing or empty `""`.
//
// 2. `struct StdioLineIO: LineIO`
//    - `init()`
//    - `readLine()` delegates to `Swift.readLine()`.
//    - `writeLine(_:)` delegates to `FileHandle.standardOutput.write(contentsOf:)`.
//
// 3. `public func serve<S: Service>(_ service: S) async throws`
//    `func serve<S: Service>(_ service: S, io: any LineIO) async throws`
//    - `serve(_:)` delegates to `serve(_:io: StdioLineIO())`.
//    - Decodes one JSON object per input line: `{ "op": String, "action": String? }`.
//    - Supported ops:
//      * `"handshake"` -> writes `{"protocol":"xiryu-stdio/v1"}\n`.
//      * `"reset"` -> awaits `service.reset()`, then awaits `service.snapshot()`,
//        writes `{"state":<snapshot>,"outcome":null}\n` (or omits null `outcome`,
//        matching `JSONEncoder` default behavior for optional `String?`).
//      * `"step"` -> requires non-nil `action` (else throws `Failure("missing action")`),
//        awaits `service.step(action)`, then awaits `service.snapshot()`, writes
//        `{"state":<snapshot>,"outcome":"applied" | "rejected"}\n`.
//        Returning `false` emits `"rejected"` together with the post-step snapshot.
//      * Any other `op` throws `Failure("unsupported operation")`.
//    - Reentrancy note: `reset()`/`step(_:)` and `snapshot()` are two separate
//      actor hops; atomic for single-caller stdio `serve`.
//    - Errors thrown by `service` or JSON decoding propagate out immediately and
//      write NO output line for the failed request.
//    - EOF (`io.readLine() == nil`) exits cleanly without throwing.
//
// 4. `final class ProcessBridgeRunner: BridgeRunner`
//    - `init(killGrace: Duration = .seconds(4), pythonExecutable: String? = nil)`
//    - Compatible with `.macOS(.v13)`: guard mutable launch/terminate/exit/cancel
//      state with `NSLock` (NOT `Synchronization.Mutex`, which requires macOS 15+).
//    - Import C signal symbols portably:
//      `#if canImport(Darwin) import Darwin #elseif canImport(Glibc) import Glibc #endif`
//    - Resolves python via `pythonExecutable` when non-nil and non-empty, else
//      `resolvePythonExecutable(environment: ProcessInfo.processInfo.environment)`.
//    - Executes `/usr/bin/env` with `[python] + arguments`, stdout piped, stderr
//      inherited (no stderr pipe deadlock).
//    - Drains stdout with `readToEnd()` on `DispatchQueue.global(qos: .userInitiated)`
//      (avoiding `readDataToEndOfFile()` Obj-C exceptions); treats `nil` as `Data()`.
//    - Cancellation & reaping (`run`):
//      * Synchronize `launched`, `exited`, `cancelled`, `pid`, `process`, and
//        `killWorkItem` under `NSLock`.
//      * If cancelled before `process.run()`, do NOT call `process.terminate()`
//        (avoids macOS `NSInvalidArgumentException`) and throw `CancellationError`.
//      * If cancelled after launch while `!exited`, send `SIGTERM` via
//        `process.terminate()` and schedule a `DispatchWorkItem` after `killGrace`
//        that re-acquires the lock and, if still `!exited && pid > 0`, calls
//        `kill(pid, SIGKILL)`.
//      * If cancellation raced between the pre-launch check and `process.run()`
//        completing, immediately send `SIGTERM` and schedule the `SIGKILL` timer
//        upon recording `launched = true` and `pid`.
//      * After `process.waitUntilExit()` finishes, mark `exited = true` and cancel
//        the `killWorkItem` under lock BEFORE returning (prevents PID reuse).
//      * If using a continuation, resume it strictly once and ONLY AFTER
//        `waitUntilExit()` completes so the subprocess is reaped before
//        `CancellationError` escapes.
//      * Check `wasCancelled || Task.isCancelled` BEFORE checking exit status so
//        cancellation always throws `CancellationError()`.
//    - Exit status (when not cancelled): fail closed unless
//      `process.terminationReason == .exit && process.terminationStatus == 0`,
//      throwing `Failure("xiryu bridge failed")`.
//
// 5. `public actor Plan`
//    - `public nonisolated let ids: [String]`
//    - `public init(bridge: String, config: String, driver: [String])`
//      Delegates to the internal initializer with `ProcessBridgeRunner()`.
//    - `init(bridge: String, config: String, driver: [String], runner: any BridgeRunner)`
//      Calls `runner.list(arguments: [bridge, "list", config])` and decodes
//      `[String]`. If `list` throws, decoding fails, or the decoded list is empty
//      (`[]`), sets `ids = ["plan collection failed"]`, caches the failure in
//      `execution = Task { throw error }` (using `Failure("empty plan")` for `[]`),
//      and never calls `runner.run`.
//    - `public func check(_ id: String) async throws`
//      * First calls `try Task.checkCancellation()` so a pre-cancelled task throws
//        `CancellationError` without launching `runner.run`.
//      * Lazily creates and caches a single detached `Task<PlanReport, Error>`
//        (`execution`) before the first suspension so concurrent callers share
//        at most one `runner.run(arguments: [bridge, "run", config] + driver)` call.
//      * Waiter accounting (`activeWaiters` / per-waiter cancellation):
//        - If `execution` has already settled, return its result immediately.
//        - Track active waiters across concurrent callers.
//        - When 1 of N (> 1) concurrent waiters is cancelled, immediately throw
//          `CancellationError` to that waiter WITHOUT cancelling `execution`, so
//          surviving waiters receive the shared `PlanReport` from the single run.
//        - When the last remaining waiter cancels while `execution` is still
//          running, cancel `execution` (keeping it cached so `run` is called at
//          most once) and await its termination/reaping before propagating
//          `CancellationError`.
//      * Report validation (fail-closed):
//        - `guard let row = report.cases[id] else { throw Failure("missing case") }`
//        - `guard row.status == "PASS" else { throw Failure(row.message) }`
//        - `guard report.status == "CONFORMS" else { throw Failure("whole plan: \(report.status)") }`
