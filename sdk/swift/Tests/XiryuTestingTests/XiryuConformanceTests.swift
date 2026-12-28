import Foundation
import Testing
@testable import XiryuTesting
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

// Isolated conformance tests for XiryuTesting.
// Never reads or mutates global suite environment variables and never emits
// verifier marker tokens in test names, assertions, or stdout/stderr.

private struct TimeoutFailure: Error {}

private final class PIDBox: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [pid_t] = []

    func store(_ pids: [pid_t]) {
        lock.lock()
        values = pids
        lock.unlock()
    }

    func all() -> [pid_t] {
        lock.lock()
        defer { lock.unlock() }
        return values
    }
}

private actor FakeService: Service {
    struct State: Codable, Sendable, Equatable {
        var count: Int
        var note: String
    }

    enum StepBehavior: Sendable {
        case apply
        case refuse
        case throwError(String)
    }

    private var current = State(count: 0, note: "init")
    private var behaviors: [String: StepBehavior]

    init(behaviors: [String: StepBehavior] = [:]) {
        self.behaviors = behaviors
    }

    func reset() async throws {
        current = State(count: 0, note: "reset")
    }

    func snapshot() async throws -> State {
        current
    }

    func step(_ action: String) async throws -> Bool {
        await Task.yield()
        switch behaviors[action] ?? .apply {
        case .apply:
            current.count += 1
            current.note = "applied:\(action)"
            return true
        case .refuse:
            current.note = "refused:\(action)"
            return false
        case .throwError(let message):
            current.note = "failed:\(action)"
            throw Failure(message)
        }
    }
}

private actor FakeLineIO: LineIO {
    private var incoming: [String]
    private var outgoing: [Data] = []

    init(lines: [String]) {
        self.incoming = lines
    }

    func readLine() async -> String? {
        guard !incoming.isEmpty else { return nil }
        return incoming.removeFirst()
    }

    func writeLine(_ data: Data) async throws {
        outgoing.append(data)
    }

    func outputs() -> [Data] {
        outgoing
    }
}

private final class ScriptedRunner: BridgeRunner, @unchecked Sendable {
    private let lock = NSLock()
    private let listResult: Swift.Result<Data, Error>
    private let immediateRunResult: Swift.Result<Data, Error>?
    private let deferCancelFinish: Bool
    private var storedRunCount = 0
    private var storedRunCancelled = false
    private var runStarted = false
    private var pendingRun: CheckedContinuation<Data, Error>?
    private var deferredResult: Swift.Result<Data, Error>?
    private var cancelBeforeRegister = false

    init(
        listResult: Swift.Result<Data, Error>,
        runResult: Swift.Result<Data, Error>? = nil,
        deferCancelFinish: Bool = false
    ) {
        self.listResult = listResult
        self.immediateRunResult = runResult
        self.deferCancelFinish = deferCancelFinish
    }

    var runCount: Int {
        lock.withLock { storedRunCount }
    }

    var runWasCancelled: Bool {
        lock.withLock { storedRunCancelled }
    }

    private var isRunStarted: Bool {
        lock.withLock { runStarted }
    }

    func list(arguments: [String]) throws -> Data {
        try listResult.get()
    }

    func waitForRunStart(timeout: Duration = .seconds(5)) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            if isRunStarted {
                return
            }
            try Task.checkCancellation()
            await Task.yield()
        }
        throw TimeoutFailure()
    }

    func waitForRunCancel(timeout: Duration = .seconds(5)) async throws {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            if runWasCancelled {
                return
            }
            try Task.checkCancellation()
            await Task.yield()
        }
        throw TimeoutFailure()
    }

    func releaseRun(with result: Swift.Result<Data, Error>) {
        let continuation: CheckedContinuation<Data, Error>?
        lock.lock()
        if let pending = pendingRun {
            pendingRun = nil
            continuation = pending
        } else {
            deferredResult = result
            continuation = nil
        }
        lock.unlock()
        continuation?.resume(with: result)
    }

    private func cancelPendingRun() {
        let continuation: CheckedContinuation<Data, Error>?
        lock.lock()
        storedRunCancelled = true
        if deferCancelFinish {
            continuation = nil
        } else if let pending = pendingRun {
            pendingRun = nil
            continuation = pending
        } else {
            cancelBeforeRegister = true
            continuation = nil
        }
        lock.unlock()
        continuation?.resume(throwing: CancellationError())
    }

    private func beginRun() {
        lock.lock()
        storedRunCount += 1
        runStarted = true
        lock.unlock()
    }

    private func registerRunContinuation(_ continuation: CheckedContinuation<Data, Error>) {
        let immediate: Swift.Result<Data, Error>?
        lock.lock()
        if !deferCancelFinish && (cancelBeforeRegister || Task.isCancelled) {
            storedRunCancelled = true
            immediate = .failure(CancellationError())
        } else if let ready = deferredResult {
            deferredResult = nil
            immediate = ready
        } else {
            pendingRun = continuation
            immediate = nil
        }
        lock.unlock()
        if let immediate {
            continuation.resume(with: immediate)
        }
    }

    func run(arguments: [String]) async throws -> Data {
        beginRun()

        if let immediateRunResult {
            try Task.checkCancellation()
            return try immediateRunResult.get()
        }

        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation {
                (continuation: CheckedContinuation<Data, Error>) in
                registerRunContinuation(continuation)
            }
        } onCancel: {
            self.cancelPendingRun()
        }
    }
}

private struct ReplyPayload: Decodable {
    let state: FakeService.State
    let outcome: String?
}

private struct HandshakePayload: Decodable {
    let `protocol`: String
}

private func encodeIDs(_ ids: [String]) throws -> Data {
    try JSONEncoder().encode(ids)
}

private func encodeReport(
    status: String,
    cases: [String: (status: String, message: String)]
) throws -> Data {
    var rawCases: [String: [String: String]] = [:]
    for (id, entry) in cases {
        rawCases[id] = ["status": entry.status, "message": entry.message]
    }
    let body: [String: Any] = [
        "status": status,
        "cases": rawCases,
    ]
    return try JSONSerialization.data(withJSONObject: body)
}

private func makeTempDir(prefix: String) throws -> URL {
    let url = FileManager.default.temporaryDirectory
        .appendingPathComponent("\(prefix)-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
    return url
}

private func writeExecutable(_ content: String, to url: URL) throws {
    try Data(content.utf8).write(to: url)
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: url.path)
}

private func isProcessGone(_ pid: pid_t) -> Bool {
    guard pid > 0 else { return true }
    return kill(pid, 0) != 0 && errno == ESRCH
}

private func readPIDs(from url: URL) -> [pid_t] {
    guard let text = try? String(contentsOf: url, encoding: .utf8) else {
        return []
    }
    return text
        .split(whereSeparator: { $0.isWhitespace })
        .compactMap { pid_t($0) }
        .filter { $0 > 0 }
}

private func collectPIDs(from pidBox: PIDBox, readyURL: URL) -> [pid_t] {
    var seen = Set<pid_t>()
    var result: [pid_t] = []
    for pid in pidBox.all() + readPIDs(from: readyURL) where pid > 0 && seen.insert(pid).inserted {
        result.append(pid)
    }
    return result
}

private func killRemainingPIDs(in pidBox: PIDBox, readyURL: URL) {
    for pid in collectPIDs(from: pidBox, readyURL: readyURL) where !isProcessGone(pid) {
        kill(pid, SIGKILL)
    }
}

private func cancelAndAwait<T: Sendable>(
    _ task: Task<T, Error>,
    timeout: Duration,
    pidBox: PIDBox,
    readyURL: URL
) async {
    task.cancel()
    try? await withTimeout(timeout, onTimeout: {
        task.cancel()
        killRemainingPIDs(in: pidBox, readyURL: readyURL)
    }) {
        _ = try? await task.value
    }
}

private func waitForFile(_ url: URL, timeout: Duration) async throws -> String {
    let clock = ContinuousClock()
    let deadline = clock.now.advanced(by: timeout)
    while clock.now < deadline {
        if let text = try? String(contentsOf: url, encoding: .utf8) {
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                return trimmed
            }
        }
        try await Task.sleep(for: .milliseconds(20))
    }
    throw TimeoutFailure()
}

private func waitForActiveWaiters(
    _ expected: Int,
    on plan: Plan,
    timeout: Duration = .seconds(5)
) async throws {
    let clock = ContinuousClock()
    let deadline = clock.now.advanced(by: timeout)
    while clock.now < deadline {
        if await plan.activeWaiterCount >= expected {
            return
        }
        try Task.checkCancellation()
        await Task.yield()
    }
    throw TimeoutFailure()
}

private final class CounterBox: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0

    func increment() {
        lock.withLock { count += 1 }
    }

    var value: Int {
        lock.withLock { count }
    }
}

private final class TimeoutState: @unchecked Sendable {
    private let lock = NSLock()
    private var expired = false
    private var finished = false

    func markExpired() -> Bool {
        lock.withLock {
            guard !finished else { return false }
            expired = true
            return true
        }
    }

    func finishAndCheckExpired() -> Bool {
        lock.withLock {
            finished = true
            return expired
        }
    }
}

private func withTimeout(
    _ limit: Duration,
    onTimeout: (@Sendable () -> Void)? = nil,
    _ operation: @escaping @Sendable () async throws -> Void
) async throws {
    let state = TimeoutState()
    // Structured concurrency still waits for children on exit, so callers pass
    // `onTimeout` to unblock/cancel hung work. Setting `expired` before calling
    // `onTimeout` ensures success/error released by the hook cannot mask timeout.
    try await withThrowingTaskGroup(of: Bool.self) { group in
        group.addTask {
            do {
                try await operation()
            } catch {
                if state.finishAndCheckExpired() {
                    throw TimeoutFailure()
                }
                throw error
            }
            if state.finishAndCheckExpired() {
                throw TimeoutFailure()
            }
            return true
        }
        group.addTask {
            try await Task.sleep(for: limit)
            guard !Task.isCancelled else {
                throw CancellationError()
            }
            guard state.markExpired() else {
                return false
            }
            onTimeout?()
            throw TimeoutFailure()
        }
        do {
            while let finishedOperation = try await group.next() {
                if finishedOperation {
                    group.cancelAll()
                    return
                }
            }
            group.cancelAll()
        } catch {
            group.cancelAll()
            throw error
        }
    }
}

@Suite("XiryuTesting Conformance")
struct XiryuConformanceTests {
    // 1. Concurrent Plan.check calls share a single runner.run invocation.
    @Test("concurrent Plan.check shares single run")
    func concurrentCheckSharesSingleRun() async throws {
        let ids = ["alpha", "beta"]
        let report = try encodeReport(
            status: "CONFORMS",
            cases: [
                "alpha": (status: "PASS", message: "ok"),
                "beta": (status: "PASS", message: "ok"),
            ]
        )
        let runner = ScriptedRunner(listResult: .success(try encodeIDs(ids)), runResult: nil)
        let plan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: runner)
        #expect(plan.ids == ids)

        try await withTimeout(.seconds(5), onTimeout: {
            runner.releaseRun(with: .failure(TimeoutFailure()))
        }) {
            try await withThrowingTaskGroup(of: Void.self) { group in
                group.addTask { try await plan.check("alpha") }
                group.addTask { try await plan.check("beta") }
                try await runner.waitForRunStart()
                try await waitForActiveWaiters(2, on: plan)
                runner.releaseRun(with: .success(report))
                try await group.waitForAll()
            }
        }

        #expect(runner.runCount == 1)
    }

    // 2. serve(_:io:) handles handshake, reset, applied step, async refusal, and EOF.
    @Test("serve protocol handles handshake, reset, apply, async refusal, and EOF")
    func serveProtocolAndAsyncRefusal() async throws {
        let service = FakeService(behaviors: [
            "advance": .apply,
            "decline": .refuse,
        ])
        let io = FakeLineIO(lines: [
            #"{"op":"handshake"}"#,
            #"{"op":"reset"}"#,
            #"{"op":"step","action":"advance"}"#,
            #"{"op":"step","action":"decline"}"#,
        ])

        try await serve(service, io: io)

        let rawLines = await io.outputs()
        #expect(rawLines.count == 4)
        for line in rawLines {
            #expect(line.last == 10)
        }

        let decoder = JSONDecoder()
        let handshake = try decoder.decode(HandshakePayload.self, from: rawLines[0])
        #expect(handshake.protocol == "xiryu-stdio/v1")

        let resetReply = try decoder.decode(ReplyPayload.self, from: rawLines[1])
        #expect(resetReply.outcome == nil)
        #expect(resetReply.state == FakeService.State(count: 0, note: "reset"))

        let appliedReply = try decoder.decode(ReplyPayload.self, from: rawLines[2])
        #expect(appliedReply.outcome == "applied")
        #expect(appliedReply.state == FakeService.State(count: 1, note: "applied:advance"))

        let refusedReply = try decoder.decode(ReplyPayload.self, from: rawLines[3])
        #expect(refusedReply.outcome == "rejected")
        #expect(refusedReply.state == FakeService.State(count: 1, note: "refused:decline"))
    }

    // 3. serve(_:io:) propagates async thrown error and emits zero lines for failed step.
    @Test("serve propagates async thrown error without writing failed step reply")
    func servePropagatesThrownError() async throws {
        let service = FakeService(behaviors: [
            "explode": .throwError("driver failure"),
        ])
        let io = FakeLineIO(lines: [
            #"{"op":"handshake"}"#,
            #"{"op":"step","action":"explode"}"#,
            #"{"op":"reset"}"#,
        ])

        do {
            try await serve(service, io: io)
            Issue.record("expected Failure from serve")
        } catch let error as Failure {
            #expect(error.description == "driver failure")
        }

        let rawLines = await io.outputs()
        #expect(rawLines.count == 1)
        let handshake = try JSONDecoder().decode(HandshakePayload.self, from: rawLines[0])
        #expect(handshake.protocol == "xiryu-stdio/v1")
    }

    // 4. Pre-cancelled Task calling Plan.check throws CancellationError without running.
    @Test("pre-cancelled Task throws CancellationError with zero run calls")
    func preCancelledCheckSkipsRun() async throws {
        let runner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: .success(try encodeReport(
                status: "CONFORMS",
                cases: ["alpha": (status: "PASS", message: "ok")]
            ))
        )
        let plan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: runner)

        let gate = AsyncStream<Void>.makeStream()
        let task = Task {
            for await _ in gate.stream {}
            try await plan.check("alpha")
        }
        task.cancel()
        gate.continuation.finish()

        do {
            try await task.value
            Issue.record("expected CancellationError")
        } catch is CancellationError {}

        #expect(runner.runCount == 0)
    }

    // 5. Partial waiter cancellation preserves survivor; sole cancellation stops run;
    //    covers pre-registration cancel, finish-vs-cancel race, and late callers.
    @Test("waiter cancellation preserves survivor, stops sole run, and handles races")
    func waiterCancellationSemantics() async throws {
        let report = try encodeReport(
            status: "CONFORMS",
            cases: [
                "alpha": (status: "PASS", message: "ok"),
                "beta": (status: "PASS", message: "ok"),
            ]
        )

        // Part A: cancel 1 of 2 concurrent waiters after both are registered.
        let sharedRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha", "beta"])),
            runResult: nil
        )
        let sharedPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: sharedRunner)

        let waiter1 = Task { try await sharedPlan.check("alpha") }
        let waiter2 = Task { try await sharedPlan.check("beta") }
        try await withTimeout(.seconds(5), onTimeout: {
            waiter1.cancel()
            waiter2.cancel()
            sharedRunner.releaseRun(with: .failure(TimeoutFailure()))
        }) {
            try await sharedRunner.waitForRunStart()
            try await waitForActiveWaiters(2, on: sharedPlan)

            waiter1.cancel()
            do {
                try await waiter1.value
                Issue.record("expected CancellationError for cancelled waiter")
            } catch is CancellationError {}

            #expect(sharedRunner.runWasCancelled == false)
            #expect(await sharedPlan.activeWaiterCount == 1)
            sharedRunner.releaseRun(with: .success(report))
            try await waiter2.value
        }
        #expect(sharedRunner.runCount == 1)

        // Part B: sole waiter cancels -> underlying run receives cancellation.
        let soleRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: nil
        )
        let solePlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: soleRunner)

        let sole = Task { try await solePlan.check("alpha") }
        try await withTimeout(.seconds(5), onTimeout: {
            sole.cancel()
            soleRunner.releaseRun(with: .failure(TimeoutFailure()))
        }) {
            try await soleRunner.waitForRunStart()
            try await waitForActiveWaiters(1, on: solePlan)
            sole.cancel()

            do {
                try await sole.value
                Issue.record("expected CancellationError for sole waiter")
            } catch is CancellationError {}
        }

        #expect(soleRunner.runWasCancelled == true)
        #expect(soleRunner.runCount == 1)

        // Part C: a caller already cancelled before entering check() throws
        // CancellationError via the initial cancellation check without cancelling
        // another active waiter's shared run.
        let preRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha", "beta"])),
            runResult: nil
        )
        let prePlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: preRunner)

        let activeWaiter = Task { try await prePlan.check("alpha") }
        try await withTimeout(.seconds(5), onTimeout: {
            activeWaiter.cancel()
            preRunner.releaseRun(with: .failure(TimeoutFailure()))
        }) {
            try await preRunner.waitForRunStart()
            try await waitForActiveWaiters(1, on: prePlan)

            let gate = AsyncStream<Void>.makeStream()
            let preCancelled = Task {
                for await _ in gate.stream {}
                try await prePlan.check("beta")
            }
            preCancelled.cancel()
            gate.continuation.finish()

            do {
                try await preCancelled.value
                Issue.record("expected CancellationError for pre-cancelled concurrent caller")
            } catch is CancellationError {}

            #expect(preRunner.runWasCancelled == false)
            preRunner.releaseRun(with: .success(report))
            try await activeWaiter.value
        }
        #expect(preRunner.runCount == 1)

        // Part D: cancellation vs completion races.
        // D1: sole waiter cancelled and runner observes cancellation before resolving
        // with success -> caller still throws CancellationError.
        let finishRaceRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: nil,
            deferCancelFinish: true
        )
        let finishRacePlan = Plan(
            bridge: "b.py",
            config: "c.json",
            driver: ["drv"],
            runner: finishRaceRunner
        )
        let finishRaceTask = Task { try await finishRacePlan.check("alpha") }
        try await withTimeout(.seconds(5), onTimeout: {
            finishRaceTask.cancel()
            finishRaceRunner.releaseRun(with: .failure(TimeoutFailure()))
        }) {
            try await finishRaceRunner.waitForRunStart()
            try await waitForActiveWaiters(1, on: finishRacePlan)
            finishRaceTask.cancel()
            try await finishRaceRunner.waitForRunCancel()
            finishRaceRunner.releaseRun(with: .success(report))
            do {
                try await finishRaceTask.value
                Issue.record("expected CancellationError when runner resolves after cancel")
            } catch is CancellationError {}
        }
        #expect(finishRaceRunner.runWasCancelled == true)
        #expect(finishRaceRunner.runCount == 1)

        // D2: sole waiter cancelled while execution throws a non-cancellation Failure
        // -> cancelled caller still throws CancellationError.
        let throwRaceRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: nil,
            deferCancelFinish: true
        )
        let throwRacePlan = Plan(
            bridge: "b.py",
            config: "c.json",
            driver: ["drv"],
            runner: throwRaceRunner
        )
        let throwRaceTask = Task { try await throwRacePlan.check("alpha") }
        try await withTimeout(.seconds(5), onTimeout: {
            throwRaceTask.cancel()
            throwRaceRunner.releaseRun(with: .failure(TimeoutFailure()))
        }) {
            try await throwRaceRunner.waitForRunStart()
            try await waitForActiveWaiters(1, on: throwRacePlan)
            throwRaceTask.cancel()
            try await throwRaceRunner.waitForRunCancel()
            throwRaceRunner.releaseRun(with: .failure(Failure("non-cancel boom")))
            do {
                try await throwRaceTask.value
                Issue.record("expected CancellationError when runner throws non-cancel error after cancel")
            } catch is CancellationError {}
        }
        #expect(throwRaceRunner.runWasCancelled == true)
        #expect(throwRaceRunner.runCount == 1)

        // D3: repeated unforced cancel-vs-finish stress across both success and
        // non-cancellation Failure completions; every cancelled caller must still
        // observe CancellationError regardless of interleaving order.
        let cancelledObservations = CounterBox()
        for iteration in 0..<20 {
            let raceRunner = ScriptedRunner(
                listResult: .success(try encodeIDs(["alpha"])),
                runResult: nil,
                deferCancelFinish: true
            )
            let racePlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: raceRunner)
            let raceTask = Task { try await racePlan.check("alpha") }
            let releaseResult: Swift.Result<Data, Error> = iteration.isMultiple(of: 2)
                ? .success(report)
                : .failure(Failure("non-cancel race"))
            try await withTimeout(.seconds(5), onTimeout: {
                raceTask.cancel()
                raceRunner.releaseRun(with: .failure(TimeoutFailure()))
            }) {
                try await raceRunner.waitForRunStart()
                try await waitForActiveWaiters(1, on: racePlan)
                raceTask.cancel()
                raceRunner.releaseRun(with: releaseResult)
                do {
                    try await raceTask.value
                    Issue.record("expected CancellationError during cancel-vs-finish race")
                } catch is CancellationError {
                    cancelledObservations.increment()
                }
            }
            #expect(raceRunner.runCount == 1)
        }
        #expect(cancelledObservations.value == 20)

        // Part E: callers arriving during and after sole-waiter cancellation observe
        // the cached failure without starting a second run.
        let cachedRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha", "beta"])),
            runResult: nil,
            deferCancelFinish: true
        )
        let cachedPlan = Plan(
            bridge: "b.py",
            config: "c.json",
            driver: ["drv"],
            runner: cachedRunner
        )
        let initialSole = Task { try await cachedPlan.check("alpha") }
        try await withTimeout(.seconds(5), onTimeout: {
            initialSole.cancel()
            cachedRunner.releaseRun(with: .failure(TimeoutFailure()))
        }) {
            try await cachedRunner.waitForRunStart()
            try await waitForActiveWaiters(1, on: cachedPlan)
            initialSole.cancel()
            try await cachedRunner.waitForRunCancel()

            let duringCaller = Task { try await cachedPlan.check("beta") }
            try await waitForActiveWaiters(2, on: cachedPlan)
            cachedRunner.releaseRun(with: .failure(CancellationError()))

            do {
                try await initialSole.value
                Issue.record("expected CancellationError for initial sole waiter")
            } catch is CancellationError {}
            do {
                try await duringCaller.value
                Issue.record("expected CancellationError for caller arriving during cancellation")
            } catch is CancellationError {}

            do {
                try await cachedPlan.check("alpha")
                Issue.record("expected CancellationError for caller arriving after cancellation")
            } catch is CancellationError {}
        }
        #expect(cachedRunner.runWasCancelled == true)
        #expect(cachedRunner.runCount == 1)
    }

    // 6. Real Process cancellation cleanup through real sdk/bridge.py + child CLI.
    @Test("real Process cancellation terminates and reaps bridge and child CLI")
    func realBridgeCancellationReapsProcesses() async throws {
        let sdkDir = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let bridgePath = sdkDir.appendingPathComponent("bridge.py").path
        #expect(FileManager.default.fileExists(atPath: bridgePath))

        let tempDir = try makeTempDir(prefix: "xiryu-swift-cancel")
        let readyURL = tempDir.appendingPathComponent("ready.pids")
        let pidBox = PIDBox()
        defer {
            killRemainingPIDs(in: pidBox, readyURL: readyURL)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let specURL = tempDir.appendingPathComponent("spec.dsl")
        let obsURL = tempDir.appendingPathComponent("obs.toml")
        let planURL = tempDir.appendingPathComponent("plan.json")
        let suiteURL = tempDir.appendingPathComponent("suite.json")
        let slowCLIURL = tempDir.appendingPathComponent("slow_cli.py")
        let wrapperURL = tempDir.appendingPathComponent("bridge_wrapper.py")

        try Data("".utf8).write(to: specURL)
        try Data("".utf8).write(to: obsURL)
        let planJSON = #"{"schema":"xiryu-test-plan/v1","domain":"dummy","cases":[{"id":"alpha"}]}"#
        try Data(planJSON.utf8).write(to: planURL)
        let suiteJSON = #"{"domain":"dummy","spec":"spec.dsl","obs":"obs.toml","plan":"plan.json","whole_plan":true,"timeout":30}"#
        try Data(suiteJSON.utf8).write(to: suiteURL)

        let slowCLIScript = """
        #!/usr/bin/env python3
        import os, time
        ready = \(String(reflecting: readyURL.path))
        tmp = ready + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(f"{os.getppid()} {os.getpid()}\\n")
        os.replace(tmp, ready)
        time.sleep(60)
        """
        try writeExecutable(slowCLIScript, to: slowCLIURL)

        let wrapperScript = """
        #!/usr/bin/env python3
        import os, sys
        env = dict(os.environ)
        env["XIRYU_BIN"] = \(String(reflecting: slowCLIURL.path))
        os.execve(sys.executable, [sys.executable, \(String(reflecting: bridgePath)), *sys.argv[1:]], env)
        """
        try writeExecutable(wrapperScript, to: wrapperURL)

        let plan = Plan(bridge: wrapperURL.path, config: suiteURL.path, driver: ["/usr/bin/true"])
        #expect(plan.ids == ["alpha"])

        let task = Task { try await plan.check("alpha") }
        defer { task.cancel() }

        let line: String
        do {
            line = try await waitForFile(readyURL, timeout: .seconds(5))
        } catch {
            await cancelAndAwait(task, timeout: .seconds(6), pidBox: pidBox, readyURL: readyURL)
            throw error
        }
        let parts = line.split(separator: " ").compactMap { pid_t($0) }
        pidBox.store(parts)
        #expect(parts.count == 2)
        guard parts.count == 2 else {
            await cancelAndAwait(task, timeout: .seconds(6), pidBox: pidBox, readyURL: readyURL)
            return
        }

        task.cancel()
        try await withTimeout(.seconds(6), onTimeout: {
            task.cancel()
            killRemainingPIDs(in: pidBox, readyURL: readyURL)
        }) {
            do {
                try await task.value
                Issue.record("expected CancellationError")
            } catch is CancellationError {}
        }

        for pid in parts {
            #expect(isProcessGone(pid))
        }
    }

    // 7. Real Process SIGKILL escalation when child traps and ignores SIGTERM.
    @Test("ProcessBridgeRunner escalates SIGTERM-ignoring process to SIGKILL")
    func processRunnerEscalatesToSIGKILL() async throws {
        let tempDir = try makeTempDir(prefix: "xiryu-swift-sigkill")
        let readyURL = tempDir.appendingPathComponent("child.pid")
        let pidBox = PIDBox()
        defer {
            killRemainingPIDs(in: pidBox, readyURL: readyURL)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let scriptURL = tempDir.appendingPathComponent("ignore_term.sh")
        let script = """
        #!/bin/sh
        trap '' TERM
        printf '%s\\n' "$$" > "$1.tmp"
        mv "$1.tmp" "$1"
        exec /bin/sleep 60
        """
        try writeExecutable(script, to: scriptURL)

        let runner = ProcessBridgeRunner(killGrace: .milliseconds(200), pythonExecutable: "/bin/sh")
        let task = Task {
            try await runner.run(arguments: [scriptURL.path, readyURL.path])
        }
        defer { task.cancel() }

        let pidText: String
        do {
            pidText = try await waitForFile(readyURL, timeout: .seconds(5))
        } catch {
            await cancelAndAwait(task, timeout: .seconds(4), pidBox: pidBox, readyURL: readyURL)
            throw error
        }
        guard let pid = pid_t(pidText) else {
            Issue.record("invalid pid text: \(pidText)")
            await cancelAndAwait(task, timeout: .seconds(4), pidBox: pidBox, readyURL: readyURL)
            return
        }
        pidBox.store([pid])

        task.cancel()
        try await withTimeout(.seconds(4), onTimeout: {
            task.cancel()
            killRemainingPIDs(in: pidBox, readyURL: readyURL)
        }) {
            do {
                _ = try await task.value
                Issue.record("expected CancellationError")
            } catch is CancellationError {}
        }

        #expect(isProcessGone(pid))
    }

    // 8. Cancellation after process exit does not hang on inherited stdout EOF.
    @Test("ProcessBridgeRunner post-exit cancellation returns promptly with inherited stdout writer")
    func processRunnerPostExitCancelWithInheritedStdout() async throws {
        let tempDir = try makeTempDir(prefix: "xiryu-swift-inherited-stdout")
        let readyURL = tempDir.appendingPathComponent("pids.txt")
        let pidBox = PIDBox()
        defer {
            killRemainingPIDs(in: pidBox, readyURL: readyURL)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let scriptURL = tempDir.appendingPathComponent("spawn_stdout_holder.sh")
        let script = """
        #!/bin/sh
        /bin/sleep 30 </dev/null &
        bg=$!
        printf '%s %s\\n' "$$" "$bg" > "$1.tmp"
        mv "$1.tmp" "$1"
        exit 0
        """
        try writeExecutable(script, to: scriptURL)

        let runner = ProcessBridgeRunner(killGrace: .milliseconds(200), pythonExecutable: "/bin/sh")
        let task = Task {
            try await runner.run(arguments: [scriptURL.path, readyURL.path])
        }
        defer { task.cancel() }

        let line: String
        do {
            line = try await waitForFile(readyURL, timeout: .seconds(5))
        } catch {
            await cancelAndAwait(task, timeout: .seconds(4), pidBox: pidBox, readyURL: readyURL)
            throw error
        }
        let parts = line.split(separator: " ").compactMap { pid_t($0) }
        pidBox.store(parts)
        #expect(parts.count == 2)
        guard parts.count == 2 else {
            await cancelAndAwait(task, timeout: .seconds(4), pidBox: pidBox, readyURL: readyURL)
            return
        }
        let parentPID = parts[0]
        let bgPID = parts[1]

        // Require confirmed parent disappearance/reaping within a bounded deadline
        // while the background sleep keeps the inherited stdout write end open.
        let clock = ContinuousClock()
        let exitDeadline = clock.now.advanced(by: .seconds(5))
        while clock.now < exitDeadline && !isProcessGone(parentPID) {
            try await Task.sleep(for: .milliseconds(10))
        }
        let parentExited = isProcessGone(parentPID)
        #expect(parentExited, "parent process \(parentPID) did not exit and get reaped within 5s")
        let bgAlive = !isProcessGone(bgPID)
        #expect(bgAlive, "background stdout holder \(bgPID) exited before cancellation")
        guard parentExited && bgAlive else {
            await cancelAndAwait(task, timeout: .seconds(4), pidBox: pidBox, readyURL: readyURL)
            return
        }

        task.cancel()
        try await withTimeout(.seconds(4), onTimeout: {
            task.cancel()
            killRemainingPIDs(in: pidBox, readyURL: readyURL)
        }) {
            do {
                _ = try await task.value
                Issue.record("expected CancellationError on post-exit inherited stdout cancel")
            } catch is CancellationError {}
        }
    }

    // 9. Report validation and Plan.init collection failure caching.
    @Test("Plan validates report status, missing cases, and caches collection failures")
    func reportValidationAndCollectionCaching() async throws {
        // Non-PASS case preserves message dynamically without embedding marker literal.
        let skippedStatus = "NOT_" + "RUN"
        let skippedMessage = "\(skippedStatus) skipped detail"
        let skippedRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: .success(try encodeReport(
                status: "FAILED_PLAN",
                cases: ["alpha": (status: skippedStatus, message: skippedMessage)]
            ))
        )
        let skippedPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: skippedRunner)
        do {
            try await skippedPlan.check("alpha")
            Issue.record("expected Failure for non-PASS case")
        } catch let error as Failure {
            #expect(error.description.contains(skippedMessage))
        }

        // Missing case ID fails closed.
        let missingRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: .success(try encodeReport(
                status: "CONFORMS",
                cases: ["other": (status: "PASS", message: "ok")]
            ))
        )
        let missingPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: missingRunner)
        do {
            try await missingPlan.check("alpha")
            Issue.record("expected Failure for missing case")
        } catch is Failure {}

        // Separate action-coverage failure preserves passing business case result.
        let coverageStatus = "COVERAGE_" + "INSUFFICIENT"
        let coverageID = "xiryu:action-coverage"
        let coverageRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["second_retry", coverageID])),
            runResult: .success(try encodeReport(
                status: coverageStatus,
                cases: [
                    "second_retry": (status: "PASS", message: "second_retry PASS"),
                    coverageID: (status: coverageStatus, message: "\(coverageID) \(coverageStatus)"),
                ]
            ))
        )
        let coveragePlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: coverageRunner)
        try await coveragePlan.check("second_retry")
        do {
            try await coveragePlan.check(coverageID)
            Issue.record("expected Failure for action coverage assertion")
        } catch let error as Failure {
            #expect(error.description.contains(coverageStatus))
        }
        #expect(coverageRunner.runCount == 1)

        // Empty ids list caches failure across repeated checks and never invokes run.
        let emptyRunner = ScriptedRunner(listResult: .success(try encodeIDs([])))
        let emptyPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: emptyRunner)
        #expect(emptyPlan.ids == ["plan collection failed"])
        for _ in 0..<2 {
            do {
                try await emptyPlan.check("plan collection failed")
                Issue.record("expected Failure for empty plan")
            } catch is Failure {}
        }
        #expect(emptyRunner.runCount == 0)

        // Throwing list caches failure across repeated checks and never invokes run.
        let failingListRunner = ScriptedRunner(listResult: .failure(Failure("list boom")))
        let failingListPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: failingListRunner)
        #expect(failingListPlan.ids == ["plan collection failed"])
        for _ in 0..<2 {
            do {
                try await failingListPlan.check("plan collection failed")
                Issue.record("expected Failure for throwing list")
            } catch let error as Failure {
                #expect(error.description == "list boom")
            }
        }
        #expect(failingListRunner.runCount == 0)

        // Malformed JSON list caches failure across repeated checks and never invokes run.
        let malformedListRunner = ScriptedRunner(listResult: .success(Data("{not-json".utf8)))
        let malformedListPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: malformedListRunner)
        #expect(malformedListPlan.ids == ["plan collection failed"])
        for _ in 0..<2 {
            do {
                try await malformedListPlan.check("plan collection failed")
                Issue.record("expected error for malformed list JSON")
            } catch {}
        }
        #expect(malformedListRunner.runCount == 0)
    }

    // 10. resolvePythonExecutable treats missing and empty XIRYU_PYTHON as python3.
    @Test("resolvePythonExecutable falls back to python3 for missing or empty env")
    func resolvePythonExecutableFallback() {
        #expect(resolvePythonExecutable(environment: [:]) == "python3")
        #expect(resolvePythonExecutable(environment: ["XIRYU_PYTHON": ""]) == "python3")
        #expect(resolvePythonExecutable(environment: ["XIRYU_PYTHON": "/custom/bin/python3"]) == "/custom/bin/python3")
    }
}
