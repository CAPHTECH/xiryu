import Foundation

// Phase A empty Hole stubs only. Implement in Phase B against `XiryuSpec.swift`.

func resolvePythonExecutable(environment: [String: String]) -> String {
    fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
}

struct StdioLineIO: LineIO {
    init() {}

    func readLine() async -> String? {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }

    func writeLine(_ data: Data) async throws {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }
}

final class ProcessBridgeRunner: BridgeRunner {
    init(killGrace: Duration = .seconds(4), pythonExecutable: String? = nil) {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }

    func list(arguments: [String]) throws -> Data {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }

    func run(arguments: [String]) async throws -> Data {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }
}

public func serve<S: Service>(_ service: S) async throws {
    fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
}

func serve<S: Service>(_ service: S, io: any LineIO) async throws {
    fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
}

public actor Plan {
    public nonisolated let ids: [String]

    public init(bridge: String, config: String, driver: [String]) {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }

    init(bridge: String, config: String, driver: [String], runner: any BridgeRunner) {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }

    public func check(_ id: String) async throws {
        fatalError("TODO: ASSUMPTION_NEEDED: Phase B implementation")
    }
}
