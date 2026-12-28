import Dispatch
import Foundation
#if canImport(Darwin)
import Darwin
#elseif canImport(Glibc)
import Glibc
#endif

func resolvePythonExecutable(environment: [String: String]) -> String {
    if let configured = environment["XIRYU_PYTHON"], !configured.isEmpty {
        return configured
    }
    return "python3"
}

struct StdioLineIO: LineIO {
    init() {}

    func readLine() async -> String? {
        Swift.readLine()
    }

    func writeLine(_ data: Data) async throws {
        try FileHandle.standardOutput.write(contentsOf: data)
    }
}

private final class PipeBox: @unchecked Sendable {
    let pipe: Pipe

    init(_ pipe: Pipe) {
        self.pipe = pipe
    }
}

private final class ReadResultBox: @unchecked Sendable {
    private let lock = NSLock()
    private var data = Data()
    private var error: Error?

    func store(data: Data, error: Error?) {
        lock.lock()
        self.data = data
        self.error = error
        lock.unlock()
    }

    func take() -> (data: Data, error: Error?) {
        lock.lock()
        defer { lock.unlock() }
        return (data, error)
    }
}

private final class ProcessController: @unchecked Sendable {
    private let lock = NSLock()
    private let killGrace: Duration
    private let exitSemaphore = DispatchSemaphore(value: 0)
    private var launched = false
    private var exited = false
    private var signaledExit = false
    private var cancelled = false
    private var pid: pid_t = 0
    private var process: Process?
    private var killWorkItem: DispatchWorkItem?

    init(killGrace: Duration) {
        self.killGrace = killGrace
    }

    var hasExited: Bool {
        lock.lock()
        defer { lock.unlock() }
        return exited
    }

    func prepareToLaunch(_ process: Process) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        if cancelled {
            return false
        }
        self.process = process
        return true
    }

    func didLaunch(pid: pid_t) {
        let workItemToSchedule: DispatchWorkItem?
        lock.lock()
        launched = true
        self.pid = pid
        if cancelled && !exited {
            process?.terminate()
            workItemToSchedule = createKillWorkItemLocked()
        } else {
            workItemToSchedule = nil
        }
        lock.unlock()

        if let workItemToSchedule {
            scheduleKillWorkItem(workItemToSchedule)
        }
    }

    func cancel() {
        let workItemToSchedule: DispatchWorkItem?
        lock.lock()
        cancelled = true
        if launched && !exited {
            process?.terminate()
            workItemToSchedule = createKillWorkItemLocked()
        } else {
            workItemToSchedule = nil
        }
        lock.unlock()

        if let workItemToSchedule {
            scheduleKillWorkItem(workItemToSchedule)
        }
    }

    func terminateAndWaitForExit() {
        let workItemToSchedule: DispatchWorkItem?
        let shouldWait: Bool
        lock.lock()
        if launched && !exited {
            process?.terminate()
            workItemToSchedule = createKillWorkItemLocked()
            shouldWait = true
        } else {
            workItemToSchedule = nil
            shouldWait = false
        }
        lock.unlock()

        if let workItemToSchedule {
            scheduleKillWorkItem(workItemToSchedule)
        }
        guard shouldWait else {
            return
        }

        let graceInterval = ProcessBridgeRunner.dispatchTimeInterval(from: killGrace)
        if exitSemaphore.wait(timeout: .now() + graceInterval) == .timedOut {
            escalateToSIGKILL()
            _ = exitSemaphore.wait(timeout: .now() + .seconds(2))
        }
    }

    func didFailToLaunch() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        markExitedLocked()
        return cancelled
    }

    func markExited() -> Bool {
        lock.lock()
        defer { lock.unlock() }
        markExitedLocked()
        return cancelled
    }

    private func markExitedLocked() {
        exited = true
        process = nil
        killWorkItem?.cancel()
        killWorkItem = nil
        if !signaledExit {
            signaledExit = true
            exitSemaphore.signal()
        }
    }

    private func createKillWorkItemLocked() -> DispatchWorkItem? {
        guard killWorkItem == nil else { return nil }
        let item = DispatchWorkItem { [weak self] in
            self?.escalateToSIGKILL()
        }
        killWorkItem = item
        return item
    }

    private func scheduleKillWorkItem(_ item: DispatchWorkItem) {
        let interval = ProcessBridgeRunner.dispatchTimeInterval(from: killGrace)
        DispatchQueue.global(qos: .userInitiated).asyncAfter(
            deadline: .now() + interval,
            execute: item
        )
    }

    private func escalateToSIGKILL() {
        lock.lock()
        defer { lock.unlock() }
        if !exited && launched && pid > 0 {
            _ = kill(pid, SIGKILL)
        }
    }
}

final class ProcessBridgeRunner: BridgeRunner {
    private let killGrace: Duration
    private let pythonExecutable: String

    init(killGrace: Duration = .seconds(4), pythonExecutable: String? = nil) {
        self.killGrace = killGrace
        if let configured = pythonExecutable, !configured.isEmpty {
            self.pythonExecutable = configured
        } else {
            self.pythonExecutable = resolvePythonExecutable(
                environment: ProcessInfo.processInfo.environment
            )
        }
    }

    func list(arguments: [String]) throws -> Data {
        let controller = ProcessController(killGrace: killGrace)
        let process = Process()
        let stdoutPipe = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = [pythonExecutable] + arguments
        process.standardOutput = stdoutPipe
        process.standardError = FileHandle.standardError
        process.terminationHandler = { _ in
            _ = controller.markExited()
        }

        guard controller.prepareToLaunch(process) else {
            process.terminationHandler = nil
            throw CancellationError()
        }
        do {
            try process.run()
        } catch {
            _ = controller.didFailToLaunch()
            process.terminationHandler = nil
            throw error
        }
        controller.didLaunch(pid: process.processIdentifier)

        let output: Data
        do {
            output = try stdoutPipe.fileHandleForReading.readToEnd() ?? Data()
        } catch {
            controller.terminateAndWaitForExit()
            if controller.hasExited {
                process.waitUntilExit()
            }
            _ = controller.markExited()
            process.terminationHandler = nil
            throw error
        }
        process.waitUntilExit()
        _ = controller.markExited()
        process.terminationHandler = nil

        guard process.terminationReason == .exit && process.terminationStatus == 0 else {
            throw Failure("xiryu bridge failed")
        }
        return output
    }

    func run(arguments: [String]) async throws -> Data {
        try Task.checkCancellation()
        let controller = ProcessController(killGrace: killGrace)
        let python = pythonExecutable
        do {
            let data = try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation {
                    (continuation: CheckedContinuation<Data, Error>) in
                    DispatchQueue.global(qos: .userInitiated).async {
                        let process = Process()
                        let stdoutPipe = Pipe()
                        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
                        process.arguments = [python] + arguments
                        process.standardOutput = stdoutPipe
                        process.standardError = FileHandle.standardError
                        process.terminationHandler = { _ in
                            _ = controller.markExited()
                        }

                        guard controller.prepareToLaunch(process) else {
                            process.terminationHandler = nil
                            continuation.resume(throwing: CancellationError())
                            return
                        }

                        do {
                            try process.run()
                        } catch {
                            let wasCancelled = controller.didFailToLaunch()
                            process.terminationHandler = nil
                            if wasCancelled {
                                continuation.resume(throwing: CancellationError())
                            } else {
                                continuation.resume(throwing: error)
                            }
                            return
                        }

                        controller.didLaunch(pid: process.processIdentifier)

                        let readBox = ReadResultBox()
                        let readDone = DispatchSemaphore(value: 0)
                        let pipeBox = PipeBox(stdoutPipe)
                        DispatchQueue.global(qos: .userInitiated).async {
                            do {
                                let data = try pipeBox.pipe.fileHandleForReading.readToEnd() ?? Data()
                                readBox.store(data: data, error: nil)
                            } catch {
                                readBox.store(data: Data(), error: error)
                                controller.terminateAndWaitForExit()
                            }
                            readDone.signal()
                        }

                        process.waitUntilExit()
                        let wasCancelled = controller.markExited()
                        process.terminationHandler = nil

                        if wasCancelled {
                            _ = readDone.wait(timeout: .now() + .milliseconds(200))
                            continuation.resume(throwing: CancellationError())
                            return
                        }

                        readDone.wait()
                        let readResult = readBox.take()
                        if let readError = readResult.error {
                            continuation.resume(throwing: readError)
                        } else if process.terminationReason == .exit &&
                            process.terminationStatus == 0
                        {
                            continuation.resume(returning: readResult.data)
                        } else {
                            continuation.resume(throwing: Failure("xiryu bridge failed"))
                        }
                    }
                }
            } onCancel: {
                controller.cancel()
            }
            try Task.checkCancellation()
            return data
        } catch is CancellationError {
            throw CancellationError()
        } catch {
            if Task.isCancelled {
                throw CancellationError()
            }
            throw error
        }
    }

    fileprivate static func dispatchTimeInterval(from duration: Duration) -> DispatchTimeInterval {
        let components = duration.components
        if components.seconds < 0 || (components.seconds == 0 && components.attoseconds <= 0) {
            return .nanoseconds(0)
        }
        let seconds = components.seconds
        let nanos = components.attoseconds / 1_000_000_000
        if seconds < Int64(Int.max / 1_000_000_000) {
            let total = seconds * 1_000_000_000 + nanos
            return .nanoseconds(Int(total))
        }
        if seconds >= Int64(Int.max) {
            return .seconds(Int.max)
        }
        return .seconds(Int(seconds))
    }
}

private struct ServeRequest: Decodable {
    let op: String
    let action: String?
}

private struct HandshakeReply: Encodable {
    let `protocol`: String
}

private struct StepReply<State: Encodable>: Encodable {
    let state: State
    let outcome: String?
}

public func serve<S: Service>(_ service: S) async throws {
    try await serve(service, io: StdioLineIO())
}

func serve<S: Service>(_ service: S, io: any LineIO) async throws {
    let decoder = JSONDecoder()
    let encoder = JSONEncoder()
    let newline = Data([0x0A])

    while let line = await io.readLine() {
        let request = try decoder.decode(ServeRequest.self, from: Data(line.utf8))
        var payload: Data
        switch request.op {
        case "handshake":
            payload = try encoder.encode(HandshakeReply(protocol: "xiryu-stdio/v1"))
        case "reset":
            try await service.reset()
            let state = try await service.snapshot()
            payload = try encoder.encode(StepReply(state: state, outcome: nil))
        case "step":
            guard let action = request.action else {
                throw Failure("missing action")
            }
            let applied = try await service.step(action)
            let state = try await service.snapshot()
            payload = try encoder.encode(
                StepReply(state: state, outcome: applied ? "applied" : "rejected")
            )
        default:
            throw Failure("unsupported operation")
        }
        payload.append(newline)
        try await io.writeLine(payload)
    }
}

public actor Plan {
    public nonisolated let ids: [String]

    private let bridge: String
    private let config: String
    private let driver: [String]
    private let runner: any BridgeRunner

    private var execution: Task<PlanReport, Error>?
    private var settledResult: Result<PlanReport, Error>?
    private var waiters: [UUID: CheckedContinuation<PlanReport, Error>] = [:]
    private var cancelledWaiters: Set<UUID> = []
    private var cancellingSoleWaiter: Set<UUID> = []

    var activeWaiterCount: Int {
        waiters.count
    }

    public init(bridge: String, config: String, driver: [String]) {
        self.init(
            bridge: bridge,
            config: config,
            driver: driver,
            runner: ProcessBridgeRunner()
        )
    }

    init(bridge: String, config: String, driver: [String], runner: any BridgeRunner) {
        self.bridge = bridge
        self.config = config
        self.driver = driver
        self.runner = runner
        do {
            let data = try runner.list(arguments: [bridge, "list", config])
            let decoded = try JSONDecoder().decode([String].self, from: data)
            guard !decoded.isEmpty else {
                throw Failure("empty plan")
            }
            self.ids = decoded
            self.settledResult = nil
        } catch {
            self.ids = ["plan collection failed"]
            self.settledResult = .failure(error)
        }
    }

    public func check(_ id: String) async throws {
        try Task.checkCancellation()
        let report = try await awaitReport()
        guard let row = report.cases[id] else {
            throw Failure("missing case")
        }
        guard row.status == "PASS" else {
            throw Failure(row.message)
        }
    }

    private func awaitReport() async throws -> PlanReport {
        try Task.checkCancellation()
        if let settledResult {
            return try settledResult.get()
        }
        if execution == nil {
            let runner = self.runner
            let arguments = [bridge, "run", config] + driver
            execution = Task.detached { [weak self] () throws -> PlanReport in
                let result: Result<PlanReport, Error>
                do {
                    let data = try await runner.run(arguments: arguments)
                    let decoded = try JSONDecoder().decode(PlanReport.self, from: data)
                    result = .success(decoded)
                } catch {
                    result = .failure(error)
                }
                await self?.finish(result)
                return try result.get()
            }
        }

        let waiterID = UUID()
        do {
            let report = try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation {
                    (continuation: CheckedContinuation<PlanReport, Error>) in
                    self.registerWaiter(id: waiterID, continuation: continuation)
                }
            } onCancel: {
                Task {
                    await self.cancelWaiter(id: waiterID)
                }
            }
            try Task.checkCancellation()
            return report
        } catch {
            try Task.checkCancellation()
            throw error
        }
    }

    private func registerWaiter(
        id: UUID,
        continuation: CheckedContinuation<PlanReport, Error>
    ) {
        if let settledResult {
            cancelledWaiters.remove(id)
            continuation.resume(with: settledResult)
            return
        }
        if cancelledWaiters.remove(id) != nil || Task.isCancelled {
            if waiters.isEmpty {
                cancellingSoleWaiter.insert(id)
                waiters[id] = continuation
                execution?.cancel()
            } else {
                continuation.resume(throwing: CancellationError())
            }
            return
        }
        waiters[id] = continuation
    }

    private func cancelWaiter(id: UUID) {
        guard settledResult == nil else {
            return
        }
        if cancellingSoleWaiter.contains(id) {
            return
        }
        guard let continuation = waiters[id] else {
            cancelledWaiters.insert(id)
            return
        }
        if waiters.count > 1 {
            waiters.removeValue(forKey: id)
            continuation.resume(throwing: CancellationError())
        } else {
            cancellingSoleWaiter.insert(id)
            execution?.cancel()
        }
    }

    private func finish(_ result: Result<PlanReport, Error>) {
        guard settledResult == nil else {
            return
        }
        settledResult = result
        let pending = waiters
        let cancelledIDs = cancellingSoleWaiter
        waiters.removeAll()
        cancellingSoleWaiter.removeAll()
        cancelledWaiters.removeAll()
        for (id, continuation) in pending {
            if cancelledIDs.contains(id) {
                continuation.resume(throwing: CancellationError())
            } else {
                continuation.resume(with: result)
            }
        }
    }
}
