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

private final class ListProcessController: @unchecked Sendable {
    private let lock = NSLock()
    private let killGrace: Duration
    private let exitSemaphore = DispatchSemaphore(value: 0)
    private var launched = false
    private var exited = false
    private var signaledExit = false
    private var sentSIGTERM = false
    private var sentSIGKILL = false
    private var pid: pid_t = 0
    private var process: Process?
    private var terminationReason: Process.TerminationReason = .exit
    private var terminationStatus: Int32 = -1

    init(killGrace: Duration) {
        self.killGrace = killGrace
    }

    func prepareToLaunch(_ process: Process) {
        lock.withLock {
            self.process = process
        }
    }

    func didLaunch(pid: pid_t) {
        lock.withLock {
            launched = true
            self.pid = pid
        }
    }

    func didFailToLaunch() {
        let exitedProcess: Process? = lock.withLock {
            exited = true
            let current = process
            process = nil
            if !signaledExit {
                signaledExit = true
                exitSemaphore.signal()
            }
            return current
        }
        exitedProcess?.terminationHandler = nil
    }

    func markExited(reason: Process.TerminationReason, status: Int32) {
        let exitedProcess: Process? = lock.withLock {
            guard !exited else { return nil }
            exited = true
            terminationReason = reason
            terminationStatus = status
            let current = process
            process = nil
            if !signaledExit {
                signaledExit = true
                exitSemaphore.signal()
            }
            return current
        }
        exitedProcess?.terminationHandler = nil
    }

    func recordAndReadExit(fallbackProcess: Process) -> (reason: Process.TerminationReason, status: Int32) {
        let (result, exitedProcess): ((Process.TerminationReason, Int32), Process?) = lock.withLock {
            if !exited {
                exited = true
                terminationReason = fallbackProcess.terminationReason
                terminationStatus = fallbackProcess.terminationStatus
                let current = process
                process = nil
                if !signaledExit {
                    signaledExit = true
                    exitSemaphore.signal()
                }
                return ((terminationReason, terminationStatus), current)
            }
            return ((terminationReason, terminationStatus), nil)
        }
        exitedProcess?.terminationHandler = nil
        return result
    }

    func terminateAndWaitForExit() -> Bool {
        let (processToTerminate, shouldWait): (Process?, Bool) = lock.withLock {
            guard launched && !exited else {
                return (nil, false)
            }
            let target: Process?
            if !sentSIGTERM {
                sentSIGTERM = true
                target = process
            } else {
                target = nil
            }
            return (target, true)
        }

        processToTerminate?.terminate()
        guard shouldWait else {
            return lock.withLock { exited }
        }

        let graceInterval = ProcessBridgeRunner.dispatchTimeInterval(from: killGrace)
        if exitSemaphore.wait(timeout: .now() + graceInterval) == .timedOut {
            escalateToSIGKILL()
            if exitSemaphore.wait(timeout: .now() + ProcessBridgeRunner.cleanupReapTimeout) == .timedOut {
                return lock.withLock { exited }
            }
        }
        return lock.withLock { exited }
    }

    private func escalateToSIGKILL() {
        let pidToKill: pid_t? = lock.withLock {
            guard !exited && launched && pid > 0 && !sentSIGKILL else {
                return nil
            }
            sentSIGKILL = true
            return pid
        }
        if let pidToKill {
            _ = kill(pidToKill, SIGKILL)
        }
    }
}

private final class RunProcessController: @unchecked Sendable {
    private struct CompletionActions {
        var sourceToResume: (any DispatchSourceRead)?
        var sourceToCancel: (any DispatchSourceRead)?
        var processToTerminate: Process?
        var killWorkItemToSchedule: DispatchWorkItem?
        var killWorkItemToCancel: DispatchWorkItem?
        var cleanupWorkItemToSchedule: DispatchWorkItem?
        var cleanupWorkItemToCancel: DispatchWorkItem?
        var exitedProcessToClear: Process?
        var continuationToResume: CheckedContinuation<Data, Error>?
        var resumeResult: Result<Data, Error>?

        func perform(on queue: DispatchQueue, killGraceInterval: DispatchTimeInterval) {
            killWorkItemToCancel?.cancel()
            cleanupWorkItemToCancel?.cancel()
            exitedProcessToClear?.terminationHandler = nil
            sourceToResume?.resume()
            sourceToCancel?.cancel()
            processToTerminate?.terminate()
            if let killWorkItemToSchedule {
                queue.asyncAfter(deadline: .now() + killGraceInterval, execute: killWorkItemToSchedule)
            }
            if let cleanupWorkItemToSchedule {
                queue.asyncAfter(
                    deadline: .now() + ProcessBridgeRunner.cleanupReapTimeout,
                    execute: cleanupWorkItemToSchedule
                )
            }
            if let continuationToResume, let resumeResult {
                continuationToResume.resume(with: resumeResult)
            }
        }
    }

    private let lock = NSLock()
    private let killGraceInterval: DispatchTimeInterval
    private let ioQueue: DispatchQueue

    private var launching = false
    private var launched = false
    private var exited = false
    private var cancelled = false
    private var cleanupTimedOut = false
    private var sentSIGTERM = false
    private var sentSIGKILL = false
    private var pid: pid_t = 0
    private var process: Process?
    private var killWorkItem: DispatchWorkItem?
    private var cleanupWorkItem: DispatchWorkItem?
    private var eof = false
    private var readError: Error?
    private var readSource: (any DispatchSourceRead)?
    private var buffer = Data()
    private var resumed = false
    private var continuation: CheckedContinuation<Data, Error>?
    private var terminationReason: Process.TerminationReason = .exit
    private var terminationStatus: Int32 = -1

    init(killGrace: Duration, ioQueue: DispatchQueue) {
        self.killGraceInterval = ProcessBridgeRunner.dispatchTimeInterval(from: killGrace)
        self.ioQueue = ioQueue
    }

    func start(
        pythonExecutable: String,
        arguments: [String],
        continuation: CheckedContinuation<Data, Error>
    ) {
        let process = Process()
        let stdoutPipe = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = [pythonExecutable] + arguments
        process.standardOutput = stdoutPipe
        process.terminationHandler = { [weak self] proc in
            self?.markExited(reason: proc.terminationReason, status: proc.terminationStatus)
        }

        let preCancelled: Bool = lock.withLock {
            self.continuation = continuation
            if cancelled {
                resumed = true
                self.continuation = nil
                return true
            }
            launching = true
            self.process = process
            return false
        }
        if preCancelled {
            process.terminationHandler = nil
            try? stdoutPipe.fileHandleForReading.close()
            try? stdoutPipe.fileHandleForWriting.close()
            continuation.resume(throwing: CancellationError())
            return
        }

        do {
            try process.run()
        } catch {
            process.terminationHandler = nil
            try? stdoutPipe.fileHandleForReading.close()
            try? stdoutPipe.fileHandleForWriting.close()
            didFailToLaunch(error: error)
            return
        }

        // Release parent's copy of the write end so EOF arrives when child and
        // any descendants close stdout.
        try? stdoutPipe.fileHandleForWriting.close()

        let readSource: (any DispatchSourceRead)?
        let setupError: Error?
        let duplicatedFD = dup(stdoutPipe.fileHandleForReading.fileDescriptor)
        let dupErr = errno
        try? stdoutPipe.fileHandleForReading.close()

        if duplicatedFD < 0 {
            readSource = nil
            setupError = Self.posixOrFailure(code: dupErr, context: "stdout dup failed")
        } else {
            let flags = fcntl(duplicatedFD, F_GETFL, 0)
            let getFlagsErr = errno
            if flags < 0 {
                _ = close(duplicatedFD)
                readSource = nil
                setupError = Self.posixOrFailure(code: getFlagsErr, context: "stdout fcntl(F_GETFL) failed")
            } else if fcntl(duplicatedFD, F_SETFL, flags | O_NONBLOCK) < 0 {
                let setFlagsErr = errno
                _ = close(duplicatedFD)
                readSource = nil
                setupError = Self.posixOrFailure(code: setFlagsErr, context: "stdout fcntl(F_SETFL) failed")
            } else {
                let source = DispatchSource.makeReadSource(fileDescriptor: duplicatedFD, queue: ioQueue)
                source.setEventHandler { [weak self] in
                    self?.handleReadEvent(fd: duplicatedFD)
                }
                source.setCancelHandler {
                    _ = close(duplicatedFD)
                }
                readSource = source
                setupError = nil
            }
        }

        var actions = CompletionActions()
        actions.sourceToResume = readSource
        lock.withLock {
            launching = false
            launched = true
            self.pid = process.processIdentifier
            if let setupError {
                if readError == nil {
                    readError = setupError
                }
                eof = true
            } else if let readSource {
                self.readSource = readSource
            }
            if !exited && (cancelled || readError != nil) {
                prepareEscalationLocked(into: &actions)
            }
            applyCompletionLocked(into: &actions)
        }
        actions.perform(on: ioQueue, killGraceInterval: killGraceInterval)
    }

    func cancel() {
        var actions = CompletionActions()
        lock.withLock {
            cancelled = true
            if launched && !exited && !launching {
                prepareEscalationLocked(into: &actions)
            }
            applyCompletionLocked(into: &actions)
        }
        actions.perform(on: ioQueue, killGraceInterval: killGraceInterval)
    }

    private func didFailToLaunch(error: Error) {
        var actions = CompletionActions()
        lock.withLock {
            launching = false
            exited = true
            actions.exitedProcessToClear = process
            process = nil
            cancelTimersLocked(into: &actions)
            if !resumed, let cont = continuation {
                resumed = true
                continuation = nil
                actions.continuationToResume = cont
                actions.resumeResult = .failure(cancelled ? CancellationError() : error)
            }
        }
        actions.perform(on: ioQueue, killGraceInterval: killGraceInterval)
    }

    private func markExited(reason: Process.TerminationReason, status: Int32) {
        var actions = CompletionActions()
        lock.withLock {
            guard !exited else { return }
            exited = true
            terminationReason = reason
            terminationStatus = status
            actions.exitedProcessToClear = process
            process = nil
            cancelTimersLocked(into: &actions)
            applyCompletionLocked(into: &actions)
        }
        actions.perform(on: ioQueue, killGraceInterval: killGraceInterval)
    }

    private func handleReadEvent(fd: Int32) {
        var localChunk = [UInt8](repeating: 0, count: 65536)
        var collected = Data()
        var hitEOF = false
        var readFailure: Error?
        let discardBytes = lock.withLock { cancelled }
        let maxReadsPerCallback = 16

        for _ in 0..<maxReadsPerCallback {
            let count = localChunk.withUnsafeMutableBytes { rawBuffer -> Int in
                guard let baseAddress = rawBuffer.baseAddress else { return 0 }
                return read(fd, baseAddress, rawBuffer.count)
            }
            if count > 0 {
                if !discardBytes {
                    collected.append(contentsOf: localChunk[0..<count])
                }
                continue
            }
            if count == 0 {
                hitEOF = true
                break
            }
            let err = errno
            if err == EINTR {
                continue
            }
            if err == EAGAIN || err == EWOULDBLOCK {
                break
            }
            readFailure = Self.posixOrFailure(code: err, context: "stdout read failed")
            break
        }

        var actions = CompletionActions()
        lock.withLock {
            if !collected.isEmpty && !cancelled {
                buffer.append(collected)
            }
            if hitEOF {
                eof = true
                cancelReadSourceLocked(into: &actions)
            }
            if let readFailure {
                if readError == nil {
                    readError = readFailure
                }
                cancelReadSourceLocked(into: &actions)
                if launched && !exited && !launching {
                    prepareEscalationLocked(into: &actions)
                }
            }
            applyCompletionLocked(into: &actions)
        }
        actions.perform(on: ioQueue, killGraceInterval: killGraceInterval)
    }

    private func escalateToSIGKILL() {
        var pidToKill: pid_t?
        var actions = CompletionActions()
        lock.withLock {
            killWorkItem = nil
            guard !exited && launched && pid > 0 && !sentSIGKILL else {
                return
            }
            sentSIGKILL = true
            pidToKill = pid
            if cleanupWorkItem == nil && !cleanupTimedOut {
                let item = DispatchWorkItem { [weak self] in
                    self?.handleCleanupTimeout()
                }
                cleanupWorkItem = item
                actions.cleanupWorkItemToSchedule = item
            }
        }
        if let pidToKill {
            _ = kill(pidToKill, SIGKILL)
        }
        actions.perform(on: ioQueue, killGraceInterval: killGraceInterval)
    }

    private func handleCleanupTimeout() {
        var actions = CompletionActions()
        lock.withLock {
            cleanupWorkItem = nil
            guard !exited else { return }
            cleanupTimedOut = true
            applyCompletionLocked(into: &actions)
        }
        actions.perform(on: ioQueue, killGraceInterval: killGraceInterval)
    }

    private func prepareEscalationLocked(into actions: inout CompletionActions) {
        if !sentSIGTERM {
            sentSIGTERM = true
            actions.processToTerminate = process
        }
        if killWorkItem == nil && !sentSIGKILL && !cleanupTimedOut {
            let item = DispatchWorkItem { [weak self] in
                self?.escalateToSIGKILL()
            }
            killWorkItem = item
            actions.killWorkItemToSchedule = item
        }
    }

    private func cancelTimersLocked(into actions: inout CompletionActions) {
        if let item = killWorkItem {
            killWorkItem = nil
            actions.killWorkItemToCancel = item
        }
        if let item = cleanupWorkItem {
            cleanupWorkItem = nil
            actions.cleanupWorkItemToCancel = item
        }
    }

    private func cancelReadSourceLocked(into actions: inout CompletionActions) {
        if let source = readSource {
            readSource = nil
            if actions.sourceToCancel == nil {
                actions.sourceToCancel = source
            }
        }
    }

    private func applyCompletionLocked(into actions: inout CompletionActions) {
        guard !resumed, !launching, let cont = continuation else {
            return
        }

        let result: Result<Data, Error>
        if cancelled {
            if !launched || exited || cleanupTimedOut {
                result = .failure(CancellationError())
            } else {
                return
            }
        } else if let readError {
            if exited || cleanupTimedOut {
                result = .failure(readError)
            } else {
                return
            }
        } else if exited && eof {
            if terminationReason == .exit && terminationStatus == 0 {
                result = .success(buffer)
            } else {
                result = .failure(Failure("xiryu bridge failed"))
            }
        } else {
            return
        }

        resumed = true
        continuation = nil
        buffer = Data()
        cancelReadSourceLocked(into: &actions)
        cancelTimersLocked(into: &actions)
        actions.continuationToResume = cont
        actions.resumeResult = result
    }

    private static func posixOrFailure(code: Int32, context: String) -> Error {
        if let posixCode = POSIXErrorCode(rawValue: code) {
            return POSIXError(posixCode)
        }
        return Failure("\(context): errno=\(code)")
    }
}

final class ProcessBridgeRunner: BridgeRunner {
    static let maxKillGraceSeconds: Int64 = 3600
    static let cleanupReapTimeout: DispatchTimeInterval = .seconds(2)
    private static let sharedIOQueue = DispatchQueue(label: "xiryu.bridge.io", qos: .userInitiated)

    private let killGrace: Duration
    private let pythonExecutable: String

    init(killGrace: Duration = .seconds(4), pythonExecutable: String? = nil) {
        self.killGrace = Self.clampedKillGrace(killGrace)
        if let configured = pythonExecutable, !configured.isEmpty {
            self.pythonExecutable = configured
        } else {
            self.pythonExecutable = resolvePythonExecutable(
                environment: ProcessInfo.processInfo.environment
            )
        }
    }

    func list(arguments: [String]) throws -> Data {
        let controller = ListProcessController(killGrace: killGrace)
        let process = Process()
        let stdoutPipe = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = [pythonExecutable] + arguments
        process.standardOutput = stdoutPipe
        process.terminationHandler = { [weak controller] proc in
            controller?.markExited(reason: proc.terminationReason, status: proc.terminationStatus)
        }

        controller.prepareToLaunch(process)
        do {
            try process.run()
        } catch {
            controller.didFailToLaunch()
            process.terminationHandler = nil
            try? stdoutPipe.fileHandleForReading.close()
            try? stdoutPipe.fileHandleForWriting.close()
            throw error
        }
        controller.didLaunch(pid: process.processIdentifier)
        try? stdoutPipe.fileHandleForWriting.close()

        let output: Data
        do {
            output = try stdoutPipe.fileHandleForReading.readToEnd() ?? Data()
        } catch {
            let didExit = controller.terminateAndWaitForExit()
            if didExit {
                process.waitUntilExit()
                process.terminationHandler = nil
            }
            try? stdoutPipe.fileHandleForReading.close()
            throw error
        }
        try? stdoutPipe.fileHandleForReading.close()
        process.waitUntilExit()
        let exitInfo = controller.recordAndReadExit(fallbackProcess: process)
        process.terminationHandler = nil

        guard exitInfo.reason == .exit && exitInfo.status == 0 else {
            throw Failure("xiryu bridge failed")
        }
        return output
    }

    func run(arguments: [String]) async throws -> Data {
        try Task.checkCancellation()
        let controller = RunProcessController(
            killGrace: killGrace,
            ioQueue: Self.sharedIOQueue
        )
        let python = pythonExecutable
        do {
            let data = try await withTaskCancellationHandler {
                try await withCheckedThrowingContinuation {
                    (continuation: CheckedContinuation<Data, Error>) in
                    controller.start(
                        pythonExecutable: python,
                        arguments: arguments,
                        continuation: continuation
                    )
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

    private static func clampedKillGrace(_ duration: Duration) -> Duration {
        let components = duration.components
        if components.seconds < 0 || (components.seconds == 0 && components.attoseconds <= 0) {
            return .zero
        }
        if components.seconds >= maxKillGraceSeconds {
            return .seconds(maxKillGraceSeconds)
        }
        if components.attoseconds < 0 {
            let normalizedSeconds = components.seconds - 1
            let normalizedAtto = components.attoseconds + 1_000_000_000_000_000_000
            return Duration(secondsComponent: normalizedSeconds, attosecondsComponent: normalizedAtto)
        }
        return duration
    }

    fileprivate static func dispatchTimeInterval(from duration: Duration) -> DispatchTimeInterval {
        let components = duration.components
        if components.seconds < 0 || (components.seconds == 0 && components.attoseconds <= 0) {
            return .nanoseconds(0)
        }
        let seconds = components.seconds
        if seconds >= maxKillGraceSeconds {
            return .seconds(Int(maxKillGraceSeconds))
        }
        let nanosFromAtto = components.attoseconds / 1_000_000_000
        let totalNanos = seconds * 1_000_000_000 + nanosFromAtto
        if totalNanos <= 0 {
            return .nanoseconds(0)
        }
        let maxNanos = maxKillGraceSeconds * 1_000_000_000
        if totalNanos >= maxNanos {
            return .seconds(Int(maxKillGraceSeconds))
        }
        if totalNanos > Int64(Int.max) {
            return .seconds(Int(totalNanos / 1_000_000_000))
        }
        return .nanoseconds(Int(totalNanos))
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
