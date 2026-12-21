import CryptoKit
import Darwin
import Foundation

/// The read engine's Python code: MailCTL's package as the build packed it
/// into one zip file, pinned by the digest compiled into this executable
/// (EngineDigest.swift).
///
/// The app bundle belongs to the user, so any process running as the user can
/// change a file in it after the host has checked the app's signature. So the
/// engine's code is never imported from the bundle. For each read the host
/// reads the zip into memory, checks its digest, and hands those same bytes to
/// Python through its standard input (PythonRunner.bootstrap). No file on disk
/// sits between the check and the import.
enum EngineArchive {
    static let relativePath = "Contents/Resources/mailctl-engine.zip"
    /// Far above the real size (a few MiB), and low enough that a swapped
    /// file cannot make the host read gigabytes.
    static let largest = 64 << 20

    static let notPackaged = HostError.hostUnhealthy(
        "This MailCTL Capability Host is not a packaged build: it carries no engine digest, " +
        "so it runs no reads. Build the app with scripts/build_distribution.py, or reinstall MailCTL."
    )

    /// `data`, if it is the archive this executable was built with.
    static func verified(_ data: Data, expected: String = packagedEngineSHA256) throws -> Data {
        guard !expected.isEmpty else { throw notPackaged }
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        guard digest == expected else {
            throw HostError.hostUnhealthy("MailCTL's engine code in the app has been changed. Reinstall MailCTL.")
        }
        return data
    }

    /// Read the archive from the verified app and check it.
    static func load(appPath: String, expected: String = packagedEngineSHA256) throws -> Data {
        // Checked first, so a plain `swift build` says why it cannot read
        // rather than that a file is missing.
        guard !expected.isEmpty else { throw notPackaged }
        let missing = HostError.hostUnhealthy("MailCTL's engine code is missing from the app. Reinstall MailCTL.")
        // Non-blocking and a regular file, so a named pipe swapped in cannot
        // hold the host (and every other caller) waiting.
        let path = URL(fileURLWithPath: appPath).appendingPathComponent(relativePath).path
        let fd = open(path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC)
        var info = stat()
        guard fd >= 0 else { throw missing }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG else { throw missing }
        guard let data = try? handle.read(upToCount: largest + 1), data.count <= largest else { throw missing }
        return try verified(data, expected: expected)
    }
}

enum PythonRunner {
    struct Result {
        var exitCode: Int
        var stdout: Data
        var stderr: Data
    }

    /// The longest a read may run, in seconds. The client asks for 180 at
    /// most (`mailctl/broker.py`). While a read runs the host refuses every
    /// other read and change, so a caller that asked for a later deadline
    /// would hold that slot; this stops it a little after any real client
    /// would have given up.
    static let longestRead: TimeInterval = 200

    /// How long the read whose client set `deadlineEpoch` may run.
    static func timeout(deadlineEpoch: Double?, now: Double = Date().timeIntervalSince1970) -> TimeInterval {
        guard let deadlineEpoch, deadlineEpoch.isFinite else { return 180 }
        return min(max(deadlineEpoch - now, 0.1), longestRead)
    }

    /// The program Python runs with `-c`. It reads the engine archive from
    /// standard input, serves `mailctl` from those bytes through a finder at
    /// the head of `sys.meta_path`, and runs `mailctl.host_runtime`. The app's
    /// folders are never on `sys.path`: with `-I` the import path holds only
    /// the root-owned standard library. Modules load from their sealed
    /// bytecode when the archive has it for this Python, from source
    /// otherwise. `get_source` gives tracebacks their lines. `runpy` needs
    /// `get_code`. Plain Python 3.9 syntax, so the tests can run it with the
    /// system's Python.
    static let bootstrap = #"""
import io, marshal, runpy, sys, zipfile
from importlib.machinery import ModuleSpec
archive = zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read()))
names = set(archive.namelist())
def located(name):
    base = name.replace('.', '/')
    for file, package in ((base + '/__init__.py', True), (base + '.py', False)):
        if file in names:
            return file, package
    return None, False
class Engine:
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        file, package = located(name)
        return ModuleSpec(name, cls, origin=file, is_package=package) if file else None
    @staticmethod
    def create_module(spec):
        return None
    @staticmethod
    def get_code(name):
        file = located(name)[0]
        folder, _, stem = file.rpartition('/')
        cached = (folder + '/' if folder else '') + '__pycache__/' + stem[:-3] + '.' + sys.implementation.cache_tag + '.pyc'
        if cached in names:
            return marshal.loads(archive.read(cached)[16:])
        return compile(archive.read(file), file, 'exec', dont_inherit=True)
    @staticmethod
    def get_source(name):
        file = located(name)[0]
        return archive.read(file).decode('utf-8') if file else None
    @classmethod
    def exec_module(cls, module):
        exec(cls.get_code(module.__spec__.name), module.__dict__)
sys.meta_path.insert(0, Engine)
runpy.run_module('mailctl.host_runtime', run_name='__main__')
"""#

    /// Holds what the two reader queues collect while the child runs.
    /// The semaphores in `run` order every write before the matching read,
    /// so no extra locking is needed. The compiler cannot see that ordering,
    /// which is what `@unchecked` records.
    private final class Captured: @unchecked Sendable {
        var stdout = Data()
        var stderr = Data()
    }

    /// Run one hosted read in the packaged Python, and stop it at the
    /// client's deadline or as soon as `hungUp` says the client has gone.
    static func run(argv: [String], deadlineEpoch: Double?, hungUp: () -> Bool) throws -> Result {
        guard let host = verifiedRunningHost() else {
            throw HostError.hostUnhealthy("The installed app signature is invalid. Reinstall MailCTL.")
        }
        // The interpreter is the one the checked manifest names. The app's
        // path file is not read again: it could have changed since.
        let python: URL
        do {
            python = try installPackagedPython(host: host, install: false)
        } catch {
            throw HostError.hostUnhealthy("MailCTL's protected Python is missing or has been changed. Reinstall MailCTL.")
        }
        let engine = try EngineArchive.load(appPath: host.appPath)
        var environment = [
            "MAILCTL_CAPABILITY_HOST_ACTIVE": "1",
            "HOME": FileManager.default.homeDirectoryForCurrentUser.path,
            "LANG": "en_US.UTF-8",
            "NO_COLOR": "1",
            "PATH": "/usr/bin:/bin",
            "TMPDIR": "/private/tmp",
        ]

        if let support = ProcessInfo.processInfo.environment["MAILCTL_SUPPORT_DIR"] {
            environment["MAILCTL_SUPPORT_DIR"] = support
        }
        return try launch(
            python: python,
            engine: engine,
            argv: argv,
            environment: environment,
            workingDirectory: URL(fileURLWithPath: host.runtimePath),
            timeout: timeout(deadlineEpoch: deadlineEpoch),
            hungUp: hungUp
        )
    }

    /// Start `python` on the engine archive `engine`, which it reads from
    /// its standard input, and collect what it prints.
    static func launch(
        python: URL,
        engine: Data,
        argv: [String],
        environment: [String: String],
        workingDirectory: URL,
        timeout: TimeInterval,
        hungUp: () -> Bool
    ) throws -> Result {
        let process = Process()
        process.executableURL = python
        // Only the checked archive supplies MailCTL's code. Ignore user site
        // packages, Python environment variables, the working directory, and
        // bytecode caches.
        process.arguments = ["-I", "-S", "-B", "-c", bootstrap] + argv
        process.environment = environment
        process.currentDirectoryURL = workingDirectory
        // A hosted read is work someone is waiting on. Without this the child
        // inherits the LaunchAgent's background class and runs about 4x slower.
        process.qualityOfService = .userInitiated
        let stdin = Pipe()
        let stdout = Pipe()
        let stderr = Pipe()
        process.standardOutput = stdout
        process.standardError = stderr
        process.standardInput = stdin

        // Drain both pipes while the child runs. A macOS pipe buffer holds
        // 64 KiB: reading only after exit deadlocks every command whose output
        // is larger, until the client deadline kills it.
        let captured = Captured()
        let outDone = DispatchSemaphore(value: 0)
        let errDone = DispatchSemaphore(value: 0)
        let exited = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in exited.signal() }

        let feed = stdin.fileHandleForWriting
        do {
            try process.run()
        } catch {
            try? feed.close()
            throw HostError.hostUnhealthy("could not spawn bundled Python: \(error.localizedDescription)")
        }

        // The archive is larger than a pipe holds, so it is written while the
        // child reads it. Closing the pipe is the end of the archive. A child
        // that dies first makes the write fail (SIGPIPE is ignored, see
        // HostIO.ignoreBrokenPipe), and the exit is reported below.
        DispatchQueue.global(qos: .userInitiated).async {
            try? feed.write(contentsOf: engine)
            try? feed.close()
        }
        DispatchQueue.global(qos: .userInitiated).async {
            captured.stdout = stdout.fileHandleForReading.readDataToEndOfFile()
            outDone.signal()
        }
        DispatchQueue.global(qos: .userInitiated).async {
            captured.stderr = stderr.fileHandleForReading.readDataToEndOfFile()
            errDone.signal()
        }

        // Wait in short steps, and look at the client between them. While
        // this read runs the host refuses every other command, so a client
        // that hung up (Ctrl-C, or an MCP call that gave up) stops it now
        // rather than at the deadline. Only reads come here: a change sent
        // to Mail is never stopped this way.
        let giveUp = DispatchTime.now() + timeout
        var stopped: String?
        while stopped == nil, exited.wait(timeout: .now() + 0.1) == .timedOut {
            if hungUp() {
                stopped = "the client hung up, so the hosted command was stopped."
            } else if DispatchTime.now() >= giveUp {
                stopped = "hosted command exceeded its client deadline and was stopped."
            }
        }
        if let stopped {
            process.terminate()
            if exited.wait(timeout: .now() + 2) == .timedOut {
                kill(process.processIdentifier, SIGKILL)
                _ = exited.wait(timeout: .now() + 2)
            }
            // Bound these. Killing the child closes its end of the pipes, so the
            // readers normally finish at once. They would not if a grandchild had
            // inherited the write end and outlived the child, because
            // readDataToEndOfFile waits for every writer to close: an unbounded
            // wait here would hang the host on the path meant to stop hangs. The
            // output is discarded on this path, so a bound costs nothing.
            _ = outDone.wait(timeout: .now() + 5)
            _ = errDone.wait(timeout: .now() + 5)
            throw HostError.timeout(stopped)
        }
        // Unbounded on purpose. The child exited of its own accord, so the only
        // thing that can hold these open is a grandchild still owning the write
        // end, and nothing on the hosted path spawns one: mailctl/engine,
        // host_runtime.py and capability_policy.py contain no subprocess, fork or
        // exec. If that ever stops being true, bound these too and throw rather
        // than returning short output, because truncation here is silent and a
        // caller cannot tell it from a genuinely small result.
        outDone.wait()
        errDone.wait()
        // A signal number is not an exit code. Reporting it as one told the
        // client a crashed read had completed.
        if process.terminationReason == .uncaughtSignal {
            throw HostError.hostUnhealthy("the hosted command was stopped by signal \(process.terminationStatus).")
        }
        return Result(
            exitCode: Int(process.terminationStatus),
            stdout: captured.stdout,
            stderr: captured.stderr
        )
    }

}
