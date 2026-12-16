import Darwin
import Foundation

struct ReaderError: LocalizedError {
    let errorDescription: String?
    init(_ message: String) { errorDescription = message }
}

struct CLI: Hashable, Sendable {
    let executable: URL
    let stateHome: String?
    private let identity: FileIdentity

    private struct FileIdentity: Hashable, Sendable {
        let device, inode, size: UInt64
        let modified: Date

        init(_ path: String) throws {
            let attributes = try? FileManager.default.attributesOfItem(atPath: path)
            guard attributes?[.type] as? FileAttributeType == .typeRegular,
                  let device = attributes?[.systemNumber] as? NSNumber,
                  let inode = attributes?[.systemFileNumber] as? NSNumber,
                  let size = attributes?[.size] as? NSNumber,
                  let modified = attributes?[.modificationDate] as? Date else {
                throw ReaderError("Choose a regular executable in Connection.")
            }
            self.device = device.uint64Value
            self.inode = inode.uint64Value
            self.size = size.uint64Value
            self.modified = modified
        }
    }

    func verifyClient() throws {
        guard try FileIdentity(executable.path) == identity else {
            throw ReaderError("The client changed. Review it in Connection.")
        }
    }

    init(path: String, stateHome: String) throws {
        guard path.hasPrefix("/"), FileManager.default.isExecutableFile(atPath: path) else {
            throw ReaderError("Choose an installed Harness executable by its absolute path.")
        }
        guard stateHome.isEmpty || stateHome.hasPrefix("/") else {
            throw ReaderError("Use an absolute state directory.")
        }
        executable = URL(fileURLWithPath: path).resolvingSymlinksInPath()
        identity = try FileIdentity(executable.path)
        self.stateHome = stateHome.isEmpty ? nil : stateHome
    }

    // A single worker owns and reaps this read process on every exit path.
    func run(_ arguments: [String], timeout: Duration = .seconds(12),
             byteLimit: Int = 4 * 1024 * 1024) async throws -> (Data, Int32) {
        let worker = Task.detached(priority: .userInitiated) { () throws -> (Data, Int32) in
            try Task.checkCancellation()
            let pipe = Pipe()
            defer { try? pipe.fileHandleForReading.close() }
            var environment = ProcessInfo.processInfo.environment
            environment["XDG_STATE_HOME"] = stateHome
            let fd = pipe.fileHandleForReading.fileDescriptor
            guard fcntl(fd, F_SETFL, O_NONBLOCK) == 0 else {
                throw ReaderError("Could not prepare the CLI output pipe.")
            }
            let deadline = ContinuousClock.now + timeout
            let reads = ReadProcesses.shared
            try verifyClient()
            let readID = try reads.start(executable: executable.path, arguments: arguments,
                                         environment: environment, output: pipe.fileHandleForWriting.fileDescriptor)
            defer { reads.finish(readID) }
            try pipe.fileHandleForWriting.close()
            var data = Data()
            var bytes = [UInt8](repeating: 0, count: 16_384)
            var eof = false
            while true {
                try Task.checkCancellation()
                guard ContinuousClock.now < deadline else { throw ReaderError("CLI read timed out.") }
                if !eof {
                    let count = read(fd, &bytes, bytes.count)
                    if count > 0 {
                        guard count <= byteLimit - data.count else {
                            throw ReaderError("CLI output exceeded the size limit.")
                        }
                        data.append(contentsOf: bytes.prefix(count))
                        continue
                    }
                    if count == 0 { eof = true }
                    else if errno != EAGAIN && errno != EINTR {
                        throw ReaderError("Could not read CLI output.")
                    }
                }
                if eof, let status = try reads.exitStatus(readID) { return (data, status) }
                if eof { try await Task.sleep(for: .milliseconds(20)) }
                else {
                    var event = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
                    _ = poll(&event, 1, 20)
                }
            }
        }
        return try await withTaskCancellationHandler {
            try await worker.value
        } onCancel: { worker.cancel() }
    }

    func version() async throws -> String {
        let (data, status) = try await run(["--version"], byteLimit: 256)
        let line = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        guard status == 0, line.range(of: #"^harness [0-9]+\.[0-9]+\.[0-9]+([a-zA-Z0-9.+-]*)$"#,
                                      options: .regularExpression) != nil else {
            throw ReaderError("The selected executable returned an incompatible version response.")
        }
        return line
    }

    func inventory() async throws -> Inventory {
        let (data, status) = try await run(["teams", "--json"])
        try validate(data, status: status, command: "teams")
        let result = try JSONDecoder().decode(TeamsResponse.self, from: data).teams
        try validateTimestamp(result.refreshed_at)
        let ids = result.teams.map(\.deployment)
        guard !ids.contains(""), Set(ids).count == ids.count else {
            throw ReaderError("Teams returned an ambiguous deployment list.")
        }
        for team in result.teams {
            let keys = (team.configurations ?? []).map(\.key)
            guard !keys.contains(""), Set(keys).count == keys.count,
                  Set(team.seats.map(\.id)).count == team.seats.count else {
                throw ReaderError("The team has ambiguous configurations or seats.")
            }
        }
        return result
    }

    func usage(deployment: String, seat: String?) async throws -> UsageResponse {
        var args = ["teams", "usage", "--deployment", deployment]
        if let seat { args += ["--seat", seat] }
        let (data, status) = try await run(args + ["--json"])
        try validate(data, status: status, command: "teams usage")
        let result = try JSONDecoder().decode(UsageResponse.self, from: data)
        try validateTimestamp(result.refreshed_at)
        guard result.deployment == deployment, result.usage.seat == seat, result.usage.schema == 1 else {
            throw ReaderError("Usage response did not match the requested deployment, seat or schema.")
        }
        return result
    }

    private func validateTimestamp(_ value: String) throws {
        let format = ISO8601DateFormatter()
        guard value.hasSuffix("Z") || value.hasSuffix("+00:00") else {
            throw ReaderError("The CLI returned a refresh time without a UTC offset.")
        }
        if format.date(from: value) == nil {
            format.formatOptions.insert(.withFractionalSeconds)
            guard format.date(from: value) != nil else {
                throw ReaderError("The CLI returned an invalid refresh time.")
            }
        }
    }

    private func validate(_ data: Data, status: Int32, command: String) throws {
        guard let header = try? JSONDecoder().decode(Header.self, from: data), header.schema == 1 else {
            throw ReaderError("The CLI returned an incompatible response.")
        }
        guard status == 0, header.ok, header.category == "ok", header.command == command else {
            let categories: [Int32: String] = [2: "validation", 3: "conflict", 4: "unavailable", 5: "unresolved"]
            guard !header.ok, categories[status] == header.category else {
                throw ReaderError("CLI exit status and response disagree.")
            }
            if status == 2, command == "teams usage", header.command == nil {
                throw ReaderError("The selected CLI rejected deployment-keyed Usage. Select a compatible build in Connection.")
            }
            throw ReaderError("\(header.category.capitalized) • Could not read \(command). Check the workspace and client.")
        }
    }
}
