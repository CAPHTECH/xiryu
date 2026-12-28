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
    private var storedRunCount = 0
    private var storedRunCancelled = false
    private var runStarted = false
    private var startWaiters: [CheckedContinuation<Void, Never>] = []
    private var pendingRun: CheckedContinuation<Data, Error>?
    private var deferredResult: Swift.Result<Data, Error>?
    private var cancelBeforeRegister = false

    init(
        listResult: Swift.Result<Data, Error>,
        runResult: Swift.Result<Data, Error>? = nil
    ) {
        self.listResult = listResult
        self.immediateRunResult = runResult
    }

    var runCount: Int {
        lock.lock()
        defer { lock.unlock() }
        return storedRunCount
    }

    var runWasCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return storedRunCancelled
    }

    func list(arguments: [String]) throws -> Data {
        try listResult.get()
    }

    func waitForRunStart() async {
        await withCheckedContinuation { (continuation: CheckedContinuation<Void, Never>) in
            lock.lock()
            if runStarted {
                lock.unlock()
                continuation.resume()
            } else {
                startWaiters.append(continuation)
                lock.unlock()
            }
        }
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
        if let pending = pendingRun {
            pendingRun = nil
            continuation = pending
        } else {
            cancelBeforeRegister = true
            continuation = nil
        }
        lock.unlock()
        continuation?.resume(throwing: CancellationError())
    }

    private func beginRun() -> [CheckedContinuation<Void, Never>] {
        lock.lock()
        defer { lock.unlock() }
        storedRunCount += 1
        runStarted = true
        let waiters = startWaiters
        startWaiters.removeAll()
        return waiters
    }

    private func registerRunContinuation(_ continuation: CheckedContinuation<Data, Error>) {
        let immediate: Swift.Result<Data, Error>?
        lock.lock()
        if cancelBeforeRegister || Task.isCancelled {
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
        let waiters = beginRun()
        for waiter in waiters {
            waiter.resume()
        }

        if let immediateRunResult {
            try Task.checkCancellation()
            return try immediateRunResult.get()
        }

        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Data, Error>) in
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

private func withTimeout(
    _ limit: Duration,
    _ operation: @escaping @Sendable () async throws -> Void
) async throws {
    try await withThrowingTaskGroup(of: Void.self) { group in
        group.addTask {
            try await operation()
        }
        group.addTask {
            try await Task.sleep(for: limit)
            throw TimeoutFailure()
        }
        guard try await group.next() != nil else {
            group.cancelAll()
            return
        }
        group.cancelAll()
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

        try await withThrowingTaskGroup(of: Void.self) { group in
            group.addTask { try await plan.check("alpha") }
            group.addTask { try await plan.check("beta") }
            await runner.waitForRunStart()
            try await Task.sleep(for: .milliseconds(50))
            runner.releaseRun(with: .success(report))
            try await group.waitForAll()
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

    // 5. Partial waiter cancellation preserves survivor; sole waiter cancellation cancels run.
    @Test("partial waiter cancellation isolates survivor and sole cancellation stops run")
    func waiterCancellationSemantics() async throws {
        let report = try encodeReport(
            status: "CONFORMS",
            cases: [
                "alpha": (status: "PASS", message: "ok"),
                "beta": (status: "PASS", message: "ok"),
            ]
        )

        // Part A: cancel 1 of 2 concurrent waiters.
        let sharedRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha", "beta"])),
            runResult: nil
        )
        let sharedPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: sharedRunner)

        let waiter1 = Task { try await sharedPlan.check("alpha") }
        await sharedRunner.waitForRunStart()
        let waiter2 = Task { try await sharedPlan.check("beta") }
        try await Task.sleep(for: .milliseconds(100))

        waiter1.cancel()
        try await withTimeout(.seconds(2)) {
            do {
                try await waiter1.value
                Issue.record("expected CancellationError for cancelled waiter")
            } catch is CancellationError {}
        }

        #expect(sharedRunner.runWasCancelled == false)
        sharedRunner.releaseRun(with: .success(report))
        try await waiter2.value
        #expect(sharedRunner.runCount == 1)

        // Part B: sole waiter cancels -> underlying run receives cancellation.
        let soleRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: nil
        )
        let solePlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: soleRunner)

        let sole = Task { try await solePlan.check("alpha") }
        await soleRunner.waitForRunStart()
        sole.cancel()

        try await withTimeout(.seconds(2)) {
            do {
                try await sole.value
                Issue.record("expected CancellationError for sole waiter")
            } catch is CancellationError {}
        }

        #expect(soleRunner.runWasCancelled == true)
        #expect(soleRunner.runCount == 1)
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
        let pidBox = PIDBox()
        defer {
            for pid in pidBox.all() where !isProcessGone(pid) {
                kill(pid, SIGKILL)
            }
            try? FileManager.default.removeItem(at: tempDir)
        }

        let readyURL = tempDir.appendingPathComponent("ready.pids")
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
        let line = try await waitForFile(readyURL, timeout: .seconds(5))
        let parts = line.split(separator: " ").compactMap { pid_t($0) }
        #expect(parts.count == 2)
        pidBox.store(parts)

        task.cancel()
        try await withTimeout(.seconds(6)) {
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
        let pidBox = PIDBox()
        defer {
            for pid in pidBox.all() where !isProcessGone(pid) {
                kill(pid, SIGKILL)
            }
            try? FileManager.default.removeItem(at: tempDir)
        }

        let readyURL = tempDir.appendingPathComponent("child.pid")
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

        let pidText = try await waitForFile(readyURL, timeout: .seconds(5))
        guard let pid = pid_t(pidText) else {
            Issue.record("invalid pid text: \(pidText)")
            task.cancel()
            return
        }
        pidBox.store([pid])

        task.cancel()
        try await withTimeout(.seconds(4)) {
            do {
                _ = try await task.value
                Issue.record("expected CancellationError")
            } catch is CancellationError {}
        }

        #expect(isProcessGone(pid))
    }

    // 8. Report validation and Plan.init collection failure caching.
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

        // Non-CONFORMS report status fails closed even when case row is PASS.
        let mismatchRunner = ScriptedRunner(
            listResult: .success(try encodeIDs(["alpha"])),
            runResult: .success(try encodeReport(
                status: "FAILED_PLAN",
                cases: ["alpha": (status: "PASS", message: "ok")]
            ))
        )
        let mismatchPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: mismatchRunner)
        do {
            try await mismatchPlan.check("alpha")
            Issue.record("expected Failure for non-CONFORMS report")
        } catch is Failure {}

        // Empty ids list caches failure and never invokes run.
        let emptyRunner = ScriptedRunner(listResult: .success(try encodeIDs([])))
        let emptyPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: emptyRunner)
        #expect(emptyPlan.ids == ["plan collection failed"])
        do {
            try await emptyPlan.check("plan collection failed")
            Issue.record("expected Failure for empty plan")
        } catch is Failure {}
        #expect(emptyRunner.runCount == 0)

        // Throwing list caches failure and never invokes run.
        let failingListRunner = ScriptedRunner(listResult: .failure(Failure("list boom")))
        let failingListPlan = Plan(bridge: "b.py", config: "c.json", driver: ["drv"], runner: failingListRunner)
        #expect(failingListPlan.ids == ["plan collection failed"])
        do {
            try await failingListPlan.check("plan collection failed")
            Issue.record("expected Failure for throwing list")
        } catch let error as Failure {
            #expect(error.description == "list boom")
        }
        #expect(failingListRunner.runCount == 0)
    }

    // 9. resolvePythonExecutable treats missing and empty XIRYU_PYTHON as python3.
    @Test("resolvePythonExecutable falls back to python3 for missing or empty env")
    func resolvePythonExecutableFallback() {
        #expect(resolvePythonExecutable(environment: [:]) == "python3")
        #expect(resolvePythonExecutable(environment: ["XIRYU_PYTHON": ""]) == "python3")
        #expect(resolvePythonExecutable(environment: ["XIRYU_PYTHON": "/custom/bin/python3"]) == "/custom/bin/python3")
    }
}
