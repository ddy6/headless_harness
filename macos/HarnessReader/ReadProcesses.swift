import Darwin
import Foundation

// Each CLI and its Git helpers inherit a separate process group created at spawn.
// Keep the leader waitable until teardown so its group ID cannot be recycled.
final class ReadProcesses: @unchecked Sendable {
    static let shared = ReadProcesses()
    private let lock = NSLock()
    private var groups: [UUID: pid_t] = [:]
    private var closing = false

    func start(executable: String, arguments: [String], environment: [String: String],
               input: Int32? = nil, output: Int32) throws -> UUID {
        var attributes: posix_spawnattr_t?
        try check(posix_spawnattr_init(&attributes))
        defer { posix_spawnattr_destroy(&attributes) }
        try check(posix_spawnattr_setpgroup(&attributes, 0))
        try check(posix_spawnattr_setflags(&attributes, Int16(POSIX_SPAWN_SETPGROUP | POSIX_SPAWN_CLOEXEC_DEFAULT)))

        var files: posix_spawn_file_actions_t?
        try check(posix_spawn_file_actions_init(&files))
        defer { posix_spawn_file_actions_destroy(&files) }
        try check(posix_spawn_file_actions_addchdir_np(&files, "/"))
        if let input {
            try check(posix_spawn_file_actions_adddup2(&files, input, STDIN_FILENO))
        } else {
            try check(posix_spawn_file_actions_addopen(&files, STDIN_FILENO, "/dev/null", O_RDONLY, 0))
        }
        try check(posix_spawn_file_actions_adddup2(&files, output, STDOUT_FILENO))
        try check(posix_spawn_file_actions_addopen(&files, STDERR_FILENO, "/dev/null", O_WRONLY, 0))

        let variables = environment.map { "\($0.key)=\($0.value)" }
        return try withStrings([executable] + arguments) { argv in
            try withStrings(variables) { envp in
                lock.lock()
                defer { lock.unlock() }
                guard !closing else { throw CancellationError() }
                try Task.checkCancellation()
                var pid: pid_t = 0
                try check(posix_spawn(&pid, executable, &files, &attributes, argv, envp))
                let id = UUID()
                groups[id] = pid
                return id
            }
        }
    }

    func exitStatus(_ id: UUID) throws -> Int32? {
        lock.lock()
        defer { lock.unlock() }
        guard let pid = groups[id] else { throw CancellationError() }
        var info = siginfo_t()
        guard waitid(P_PID, id_t(pid), &info, WEXITED | WNOWAIT | WNOHANG) == 0 else {
            if errno == EINTR { return nil }
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        guard info.si_pid == pid else { return nil }
        return info.si_code == CLD_EXITED ? info.si_status : 128 + info.si_status
    }

    func finish(_ id: UUID) {
        lock.lock()
        defer { lock.unlock() }
        if let pid = groups.removeValue(forKey: id) { stopGroup(pid) }
    }

    func shutDown() {
        lock.lock()
        defer { lock.unlock() }
        closing = true
        for pid in groups.values { stopGroup(pid) }
        groups.removeAll()
    }

    private func stopGroup(_ leader: pid_t) {
        // Signal before releasing the leader, even if it has already exited.
        // The OS reaps orphaned helpers. We wait for our own direct child.
        _ = killpg(leader, SIGKILL)
        while waitpid(leader, nil, 0) == -1 && errno == EINTR {}
    }

    private func check(_ error: Int32) throws {
        if error != 0 { throw POSIXError(POSIXErrorCode(rawValue: error) ?? .EIO) }
    }

    private func withStrings<T>(_ strings: [String],
                                _ body: (UnsafeMutablePointer<UnsafeMutablePointer<CChar>?>) throws -> T) throws -> T {
        var pointers: [UnsafeMutablePointer<CChar>?] = []
        defer { for pointer in pointers { free(pointer) } }
        for string in strings {
            guard !string.utf8.contains(0) else { throw POSIXError(.EINVAL) }
            guard let copy = strdup(string) else { throw POSIXError(.ENOMEM) }
            pointers.append(copy)
        }
        pointers.append(nil)
        return try pointers.withUnsafeMutableBufferPointer { try body($0.baseAddress!) }
    }
}
