import CryptoKit
import Darwin
import Foundation
import Testing

@testable import MailCTLCapabilityHost

/// A fresh folder under the temporary directory, by its real path: the
/// attachment copier refuses any symlink, and `/var` is one.
private func scratchFolder() throws -> URL {
    let temporary = try #require(canonicalPath(URL(fileURLWithPath: NSTemporaryDirectory())))
    let folder = URL(fileURLWithPath: temporary).appendingPathComponent("mailctl-\(UUID().uuidString.prefix(8))")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
    return folder
}

private func sha256(_ data: Data) -> String {
    SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
}

/// The engine's code reaches Python only as bytes the host checked.
@Suite struct EngineArchiveTests {
    @Test func onlyTheArchiveThisBuildPinnedIsAccepted() throws {
        let archive = Data("engine".utf8)
        #expect(try EngineArchive.verified(archive, expected: sha256(archive)) == archive)
        #expect(throws: HostError.self) { try EngineArchive.verified(archive, expected: sha256(Data("other".utf8))) }
        // A plain `swift build` carries no digest and runs no reads.
        #expect(throws: HostError.self) { try EngineArchive.verified(archive, expected: "") }
    }

    /// The bootstrap imports `mailctl` from the bytes on its standard input,
    /// and never from a `mailctl` folder on disk beside it.
    @Test(.enabled(if: FileManager.default.isExecutableFile(atPath: "/usr/bin/python3")))
    func pythonRunsTheEngineFromTheBytesItIsHanded() throws {
        let folder = try scratchFolder()
        defer { try? FileManager.default.removeItem(at: folder) }
        let packed = folder.appendingPathComponent("packed/mailctl")
        try FileManager.default.createDirectory(at: packed, withIntermediateDirectories: true)
        try "".write(to: packed.appendingPathComponent("__init__.py"), atomically: true, encoding: .utf8)
        try "word = 'engine'\n".write(to: packed.appendingPathComponent("helper.py"), atomically: true, encoding: .utf8)
        try "import sys\nfrom .helper import word\nprint(word, *sys.argv[1:])\n"
            .write(to: packed.appendingPathComponent("host_runtime.py"), atomically: true, encoding: .utf8)
        // What a swap in the app's folder would plant: it must never run.
        let planted = folder.appendingPathComponent("mailctl")
        try FileManager.default.createDirectory(at: planted, withIntermediateDirectories: true)
        try "".write(to: planted.appendingPathComponent("__init__.py"), atomically: true, encoding: .utf8)
        try "print('planted')\n".write(to: planted.appendingPathComponent("host_runtime.py"), atomically: true, encoding: .utf8)

        let zip = Process()
        zip.executableURL = URL(fileURLWithPath: "/usr/bin/zip")
        zip.currentDirectoryURL = folder.appendingPathComponent("packed")
        zip.arguments = ["-q", "-r", folder.appendingPathComponent("engine.zip").path, "mailctl"]
        try zip.run()
        zip.waitUntilExit()
        try #require(zip.terminationStatus == 0)
        let engine = try Data(contentsOf: folder.appendingPathComponent("engine.zip"))

        let result = try PythonRunner.launch(
            python: URL(fileURLWithPath: "/usr/bin/python3"),
            engine: engine,
            argv: ["inbox", "--json"],
            environment: ["PATH": "/usr/bin:/bin"],
            workingDirectory: folder,
            timeout: 30,
            hungUp: { false }
        )
        #expect(result.exitCode == 0, "\(String(decoding: result.stderr, as: UTF8.self))")
        #expect(String(decoding: result.stdout, as: UTF8.self) == "engine inbox --json\n")
    }

    @Test func aReadMayNotHoldTheHostLongerThanAnyClientWaits() {
        let now = 1_000_000.0
        #expect(PythonRunner.timeout(deadlineEpoch: now + 60, now: now) == 60)
        #expect(PythonRunner.timeout(deadlineEpoch: now + 1e9, now: now) == PythonRunner.longestRead)
        #expect(PythonRunner.timeout(deadlineEpoch: .infinity, now: now) == 180)
        #expect(PythonRunner.timeout(deadlineEpoch: now - 5, now: now) == 0.1)
        #expect(PythonRunner.timeout(deadlineEpoch: nil, now: now) == 180)
    }
}

/// The root install step never changes anything through a symlink.
@Suite struct StagedRuntimeTests {
    @Test func aSymlinkWhereTheManifestSaysFileStopsTheStepAndLeavesItsTargetAlone() throws {
        let folder = try scratchFolder()
        defer { try? FileManager.default.removeItem(at: folder) }
        let target = folder.appendingPathComponent("victim")
        try Data("keep".utf8).write(to: target)
        chmod(target.path, 0o600)
        let staging = folder.appendingPathComponent("stage")
        try FileManager.default.createDirectory(at: staging.appendingPathComponent("bin"), withIntermediateDirectories: true)
        try FileManager.default.createSymbolicLink(
            at: staging.appendingPathComponent("bin/python3.13"), withDestinationURL: target
        )
        let entries: [String: [String: Any]] = [
            "bin": ["type": "directory"],
            "bin/python3.13": ["type": "file", "executable": true],
        ]
        #expect(throws: NSError.self) {
            try sealStagedRuntime(staging, entries: entries, owner: getuid(), group: getgid())
        }
        var info = stat()
        #expect(stat(target.path, &info) == 0 && info.st_mode & 0o777 == 0o600)
    }

    @Test func aStagedTreeGetsTheManifestsModes() throws {
        let folder = try scratchFolder()
        defer { try? FileManager.default.removeItem(at: folder) }
        try FileManager.default.createDirectory(at: folder.appendingPathComponent("bin"), withIntermediateDirectories: true)
        try Data("x".utf8).write(to: folder.appendingPathComponent("bin/python3.13"))
        try Data("x".utf8).write(to: folder.appendingPathComponent("bin/notes"))
        chmod(folder.appendingPathComponent("bin/python3.13").path, 0o600)
        chmod(folder.appendingPathComponent("bin/notes").path, 0o666)
        try FileManager.default.createSymbolicLink(
            atPath: folder.appendingPathComponent("bin/python3").path, withDestinationPath: "python3.13"
        )
        try sealStagedRuntime(folder, entries: [
            "bin": ["type": "directory"],
            "bin/python3": ["type": "symlink", "target": "python3.13"],
            "bin/python3.13": ["type": "file", "executable": true],
            "bin/notes": ["type": "file", "executable": false],
        ], owner: getuid(), group: getgid())
        func mode(_ name: String) -> mode_t {
            var info = stat()
            lstat(folder.appendingPathComponent(name).path, &info)
            return info.st_mode & 0o777
        }
        #expect(mode("bin/python3.13") == 0o755)
        #expect(mode("bin/notes") == 0o644)
        #expect(mode("bin") == 0o755)
    }
}

/// Mail is handed a copy no other process can change, of a file the host
/// opened without following a link.
@Suite struct AttachmentCopiesTests {
    private struct Places {
        let folder: URL
        let staging: URL
        let mail: URL
    }

    private func places() throws -> Places {
        let folder = try scratchFolder()
        let staging = folder.appendingPathComponent("staging")
        let mail = folder.appendingPathComponent("mail-tmp")
        try FileManager.default.createDirectory(at: staging.appendingPathComponent("one"), withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: mail, withIntermediateDirectories: true)
        return Places(folder: folder, staging: staging, mail: mail)
    }

    @Test func aStagedFileIsCopiedIntoMailsFolderAndRemovedAfterwards() throws {
        let place = try places()
        defer { try? FileManager.default.removeItem(at: place.folder) }
        let staged = place.staging.appendingPathComponent("one/report.pdf")
        try Data("report".utf8).write(to: staged)
        // A forward stages the original's attachments in a folder of their
        // own, so the caller's file can share a name with one of them.
        let forwarded = place.staging.appendingPathComponent("one/forwarded/report.pdf")
        try FileManager.default.createDirectory(at: forwarded.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data("original".utf8).write(to: forwarded)

        let copies = try AttachmentCopies.make([forwarded, staged], stagingRoot: place.staging, mailTemporary: place.mail)
        #expect(copies.files.map(\.lastPathComponent) == ["report.pdf", "report.pdf"])
        #expect(copies.files.allSatisfy { $0.path.hasPrefix(place.mail.appendingPathComponent("MailCTL").path + "/") })
        #expect(try copies.files.map { try Data(contentsOf: $0) } == [Data("original".utf8), Data("report".utf8)])
        copies.remove()
        let folder = try #require(copies.folder)
        #expect(!FileManager.default.fileExists(atPath: folder.path))
    }

    /// Mail autosaves an open message five seconds after its last change and
    /// forgets its files. A pause between two files used to lose the first.
    @Test func filesMailForgotWhileOthersWereAttachedAreAttachedAgain() {
        let files = (1...5).map { URL(fileURLWithPath: "/staged/\($0).txt") }
        var inMessage: [URL] = []
        var calls = 0
        AttachmentCopies.attach(files, one: { file in
            calls += 1
            if calls == 4 { inMessage = [] }
            inMessage.append(file)
        }, listed: { inMessage.count })
        #expect(inMessage.map(\.lastPathComponent).sorted() == files.map(\.lastPathComponent))

        // Mail that does not say how many it has gets each file once.
        calls = 0
        AttachmentCopies.attach(files, one: { _ in calls += 1 }, listed: { nil })
        #expect(calls == 5)
    }

    @Test func aLinkAnywhereInTheStagedPathIsRefused() throws {
        let place = try places()
        defer { try? FileManager.default.removeItem(at: place.folder) }
        let elsewhere = place.folder.appendingPathComponent("elsewhere")
        try FileManager.default.createDirectory(at: elsewhere, withIntermediateDirectories: true)
        try Data("secret".utf8).write(to: elsewhere.appendingPathComponent("chat.db"))
        // A swapped folder, and a swapped file.
        try FileManager.default.createSymbolicLink(at: place.staging.appendingPathComponent("two"), withDestinationURL: elsewhere)
        try FileManager.default.createSymbolicLink(
            at: place.staging.appendingPathComponent("one/chat.db"),
            withDestinationURL: elsewhere.appendingPathComponent("chat.db")
        )
        for path in ["two/chat.db", "one/chat.db"] {
            #expect(throws: AttachmentCopies.Refusal.self) {
                try AttachmentCopies.make(
                    [place.staging.appendingPathComponent(path)], stagingRoot: place.staging, mailTemporary: place.mail
                )
            }
        }
        // A refused draft leaves no copy behind.
        let left = try FileManager.default.contentsOfDirectory(atPath: place.mail.appendingPathComponent("MailCTL").path)
        #expect(left.isEmpty)
    }

    @Test func aHardLinkedFileOrOneOutsideStagingIsRefused() throws {
        let place = try places()
        defer { try? FileManager.default.removeItem(at: place.folder) }
        let original = place.folder.appendingPathComponent("original")
        try Data("x".utf8).write(to: original)
        let linked = place.staging.appendingPathComponent("one/linked")
        try FileManager.default.linkItem(at: original, to: linked)
        #expect(throws: AttachmentCopies.Refusal.self) {
            try AttachmentCopies.make([linked], stagingRoot: place.staging, mailTemporary: place.mail)
        }
        #expect(throws: AttachmentCopies.Refusal.self) {
            try AttachmentCopies.make([original], stagingRoot: place.staging, mailTemporary: place.mail)
        }
    }

    @Test func withoutMailsTemporaryFolderTheDraftIsRefused() throws {
        let place = try places()
        defer { try? FileManager.default.removeItem(at: place.folder) }
        let staged = place.staging.appendingPathComponent("one/report.pdf")
        try Data("report".utf8).write(to: staged)
        #expect(throws: AttachmentCopies.Refusal.self) {
            try AttachmentCopies.make(
                [staged], stagingRoot: place.staging, mailTemporary: place.folder.appendingPathComponent("missing")
            )
        }
    }
}
