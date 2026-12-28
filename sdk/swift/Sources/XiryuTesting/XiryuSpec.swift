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
/// child process on normal exit or cancellation (or stops waiting after a
/// bounded cleanup timeout if `SIGKILL` has not been reaped yet), and returns
/// the bridge's stdout JSON report.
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
//      Clamps `killGrace` to a finite non-negative range (`0...3600` seconds)
//      so negative durations become `0` and huge `Duration` values never map to
//      `.seconds(Int.max)` or bypass bounded cleanup.
//    - Compatible with `.macOS(.v13)`: guard mutable launch/terminate/exit/cancel
//      state with `NSLock` (NOT `Synchronization.Mutex`, which requires macOS 15+).
//    - Import C signal symbols portably:
//      `#if canImport(Darwin) import Darwin #elseif canImport(Glibc) import Glibc #endif`
//    - Resolves python via `pythonExecutable` when non-nil and non-empty, else
//      `resolvePythonExecutable(environment: ProcessInfo.processInfo.environment)`.
//    - Executes `/usr/bin/env` with `[python] + arguments`, stdout piped, stderr
//      inherited (no stderr pipe deadlock).
//    - Drains stdout using event-driven nonblocking reads (`DispatchSourceRead`)
//      with explicit single-owner fd lifecycle (close exactly once after source
//      cancellation) rather than blocking `readToEnd()` on a GCD worker or
//      `readDataToEndOfFile()` Obj-C exceptions. Preserves full stdout on normal
//      exit and treats empty EOF as `Data()`.
//    - Cancellation & reaping (`run` and bounded read-error cleanup in `list`):
//      * Synchronize `launched`, `exited`, `cancelled`, `pid`, `process`, and
//        `killWorkItem` under `NSLock`, with one authoritative exit state that
//        distinguishes observed process exit from cleanup timeout.
//      * Drive completion from `process.terminationHandler` and the
//        `DispatchSourceRead` handlers (no blocking outer `waitUntilExit()` GCD
//        worker per concurrent `run` and no blocked `readToEnd()` worker held
//        until EOF after early cancellation).
//      * If cancelled before `process.run()`, do NOT call `process.terminate()`
//        (avoids macOS `NSInvalidArgumentException`) and throw `CancellationError`.
//      * If cancelled after launch while `!exited`, send `SIGTERM` via
//        `process.terminate()` and schedule a `DispatchWorkItem` after clamped
//        `killGrace` that re-acquires the lock and, if still `!exited && pid > 0`,
//        calls `kill(pid, SIGKILL)`.
//      * If cancellation raced between the pre-launch check and `process.run()`
//        completing, immediately send `SIGTERM` and schedule the `SIGKILL` timer
//        upon recording `launched = true` and `pid`.
//      * Process termination MUST be tracked independently of stdout pipe EOF
//        (register `process.terminationHandler` before `process.run()`) so a
//        descendant holding stdout open cannot keep `SIGKILL` escalation armed
//        after the bridge process has already exited (prevents PID reuse).
//      * Stdout completion MUST be cancellation-aware, including **post-exit
//        cancellation** when the bridge process has already exited while a
//        descendant still holds the inherited stdout write end open: cancelling
//        MUST cancel the read source and resume promptly with
//        `CancellationError()` instead of hanging on EOF or leaking blocked
//        workers.
//      * Mark `exited = true`, clear `process`, and cancel the `killWorkItem`
//        under lock ONLY when actual process exit is observed (via
//        `terminationHandler` or confirmed reaping). Never mark `exited = true`
//        merely because cleanup timed out.
//      * Read errors in BOTH `list` and `run` MUST apply bounded
//        `SIGTERM` -> clamped `killGrace` -> `SIGKILL` escalation (not bare
//        `terminate()` + unbounded `waitUntilExit()`), never block indefinitely
//        in `waitUntilExit()` after cleanup timeout, and preserve the original
//        read error (unless task cancellation takes precedence in `run`).
//      * Resume any continuation strictly once, after cancellation/exit state
//        is settled (and, when cancelling a live child, after bounded reaping
//        completes or hits the bounded escalation timeout).
//      * Check `wasCancelled || Task.isCancelled` BEFORE checking exit status so
//        cancellation always throws `CancellationError()`.
//    - Exit status (when not cancelled): fail closed unless
//      `process.terminationReason == .exit && process.terminationStatus == 0`,
//      throwing `Failure("xiryu bridge failed")`.
//
// 5. `public actor Plan`
//    - `public nonisolated let ids: [String]`
//    - `internal var activeWaiterCount: Int { get }`
//      Read-only count of currently registered active waiters, used by
//      conformance tests to synchronize deterministically without sleeps.
//    - `public init(bridge: String, config: String, driver: [String])`
//      Delegates to the internal initializer with `ProcessBridgeRunner()`.
//    - `init(bridge: String, config: String, driver: [String], runner: any BridgeRunner)`
//      Calls `runner.list(arguments: [bridge, "list", config])` and decodes
//      `[String]`. If `list` throws, decoding fails, or the decoded list is empty
//      (`[]`, using `Failure("empty plan")`), sets `ids = ["plan collection failed"]`,
//      caches the failure so every subsequent `check(_:)` fails with that same
//      cached error without re-invoking `list`, and never calls `runner.run`.
//    - `public func check(_ id: String) async throws`
//      * First calls `try Task.checkCancellation()` so a pre-cancelled task throws
//        `CancellationError` without launching `runner.run`.
//      * Lazily creates and caches a single detached `Task<PlanReport, Error>`
//        (`execution`) before the first suspension so concurrent callers share
//        at most one `runner.run(arguments: [bridge, "run", config] + driver)` call.
//      * Waiter accounting & cancellation:
//        - If `execution` has already settled, return its cached result immediately.
//        - Register the waiter **synchronously** inside the actor-isolated
//          `withCheckedThrowingContinuation` body before suspension (do NOT spawn
//          a nested `Task` for registration).
//        - Re-check caller `Task.isCancelled` after waking from the continuation
//          on both returning and throwing paths so a caller whose cancellation
//          raced with `finish()` still throws `CancellationError()`.
//        - Track active waiters across concurrent callers (`activeWaiterCount`).
//        - If a waiter is cancelled before registration while other waiters exist,
//          or when 1 of N (> 1) concurrent waiters is cancelled, immediately throw
//          `CancellationError` to that waiter WITHOUT cancelling `execution`, so
//          surviving waiters receive the shared `PlanReport` from the single run.
//        - When the last remaining active waiter cancels (including a sole waiter
//          cancelled before registration) while `execution` is still running,
//          cancel `execution` and await its termination/reaping before resuming
//          that waiter with `CancellationError()`; `execution` stays cached so
//          `runner.run` executes at most once per `Plan`.
//        - New callers arriving during or after sole-waiter cancellation observe
//          the cached `execution` result (including `CancellationError`) so
//          `runner.run` is never launched a second time.
//      * Report validation (fail-closed):
//        - `guard let row = report.cases[id] else { throw Failure("missing case") }`
//        - `guard row.status == "PASS" else { throw Failure(row.message) }`
//        - Do NOT require `report.status == "CONFORMS"` globally: under
//          `require_action_coverage`, `sdk/bridge.py` emits
//          `report.status == "COVERAGE_INSUFFICIENT"` while keeping passing
//          business cases as `status == "PASS"` and adding a separate
//          `"xiryu:action-coverage"` case with `status == "COVERAGE_INSUFFICIENT"`.
//          Checking each case's `row.status == "PASS"` preserves that separate
//          coverage assertion without turning passing business cases into failures.
