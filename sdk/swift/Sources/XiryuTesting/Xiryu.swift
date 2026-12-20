import Foundation

public protocol Service: Actor {
    associatedtype State: Encodable & Sendable
    func reset() async throws
    func step(_ action: String) async throws -> Bool
    func snapshot() async throws -> State
}

private struct Request: Decodable { let op: String; let action: String? }
private struct Reply<S: Encodable>: Encodable { let state: S; let outcome: String? }

public struct Failure: Error, CustomStringConvertible, Sendable {
    public let description: String
    init(_ message: String) { description = message }
}

public func serve<S: Service>(_ service: S) async throws {
    let encoder = JSONEncoder()
    while let line = readLine() {
        let request = try JSONDecoder().decode(Request.self, from: Data(line.utf8))
        var data: Data
        switch request.op {
        case "handshake":
            data = try encoder.encode(["protocol": "xiryu-stdio/v1"])
        case "reset":
            try await service.reset()
            data = try encoder.encode(Reply(state: try await service.snapshot(), outcome: nil))
        case "step":
            guard let name = request.action else { throw Failure("missing action") }
            let applied = try await service.step(name)
            data = try encoder.encode(Reply(state: try await service.snapshot(),
                                            outcome: applied ? "applied" : "rejected"))
        default:
            throw Failure("unsupported operation")
        }
        data.append(10)
        try FileHandle.standardOutput.write(contentsOf: data)
    }
}

private struct Report: Decodable {
    struct Case: Decodable { let status: String; let message: String }
    let status: String
    let cases: [String: Case]
}

public actor Plan {
    private let bridge: String
    private let config: String
    private let driver: [String]
    private var execution: Task<Report, Error>?
    public nonisolated let ids: [String]

    public init(bridge: String, config: String, driver: [String]) {
        self.bridge = bridge
        self.config = config
        self.driver = driver
        do {
            ids = try JSONDecoder().decode([String].self, from: Self.invoke([bridge, "list", config]))
        } catch {
            ids = ["plan collection failed"]
            execution = Task { throw error }
        }
    }

    private static func invoke(_ args: [String], process: Process = Process()) throws -> Data {
        let output = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = [ProcessInfo.processInfo.environment["XIRYU_PYTHON"] ?? "python3"] + args
        process.standardOutput = output
        try process.run()
        if Task.isCancelled { process.terminate() }
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw Failure("xiryu bridge failed") }
        return data
    }

    public func check(_ id: String) async throws {
        try Task.checkCancellation()
        if execution == nil {
            let args = [bridge, "run", config] + driver
            // Cache the task before the first suspension, including its failure.
            execution = Task.detached {
                let process = Process()
                return try await withTaskCancellationHandler {
                    let data = try Self.invoke(args, process: process)
                    try Task.checkCancellation()
                    return try JSONDecoder().decode(Report.self, from: data)
                } onCancel: {
                    if process.isRunning { process.terminate() }
                }
            }
        }
        let task = execution!
        let report = try await withTaskCancellationHandler {
            try await task.value
        } onCancel: {
            task.cancel()
        }
        guard let row = report.cases[id] else { throw Failure("missing case") }
        guard row.status == "PASS" else { throw Failure(row.message) }
    }
}
