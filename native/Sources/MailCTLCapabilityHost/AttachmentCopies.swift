import Darwin
import Foundation

/// Copies of a draft's attachments in Apple Mail's own container, made by this
/// host, so Mail opens a file no other process can change.
///
/// Mail opens an attachment by path, several Apple Events after the host
/// checked it, and the request comes from this host, which holds Full Disk
/// Access. The staging folder belongs to the user, so another process running
/// as the user could swap a staged file for a link to a protected one in that
/// time. Mail's container temporary folder,
/// `~/Library/Containers/com.apple.mail/Data/tmp`, refuses writes from a
/// process without Full Disk Access ("Operation not permitted", measured on
/// macOS 27 on 2026-12-06), so a copy there stays what the host wrote.
///
/// The host reads each staged file once, through a descriptor it opened from
/// "/" one folder at a time without following any symlink, and checks that
/// descriptor: a regular file, the user's own, with a single link, and no
/// larger than `largestFile`. A hard link to a protected file cannot be made
/// without Full Disk Access, so a file that passes is one the user could read
/// anyway.
struct AttachmentCopies {
    /// The folder of this draft's copies, or nil when it has none.
    let folder: URL?
    /// One copy per staged file, in order, with the staged file's name.
    let files: [URL]

    /// Mail Drop's own limit. The client stops a file of the caller's at
    /// 15 MiB (mailctl/drafts.py), but a forward carries the original's
    /// attachments at any size Mail accepted.
    static let largestFile: off_t = 5 << 30
    static let folderName = "MailCTL"

    struct Refusal: Error {
        let message: String
    }

    static func mailTemporaryDirectory() -> URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Containers/com.apple.mail/Data/tmp", isDirectory: true)
    }

    /// Copy each staged file into a new folder under `mailTemporary`.
    ///
    /// Every path must lie under `stagingRoot` as written, with no symlink in
    /// any part of it, the staging root's own path included.
    static func make(
        _ staged: [URL],
        stagingRoot: URL,
        mailTemporary: URL = mailTemporaryDirectory()
    ) throws -> AttachmentCopies {
        guard !staged.isEmpty else { return AttachmentCopies(folder: nil, files: []) }
        sweep(in: mailTemporary, olderThan: 3600)
        let root = stagingRoot.path.hasSuffix("/") ? stagingRoot.path : stagingRoot.path + "/"
        for file in staged where !file.path.hasPrefix(root) {
            throw Refusal(message: "MailCTL attaches only files it staged itself, and \(file.lastPathComponent) is not one.")
        }

        let temporary: Int32
        do {
            temporary = try openWithoutLinks(mailTemporary.path, flags: O_RDONLY | O_DIRECTORY)
        } catch {
            throw Refusal(message: (
                "Apple Mail's temporary folder (\(mailTemporary.path)) is missing, so MailCTL has nowhere safe " +
                "to hand Mail the attachments. Open Mail once, then try again."
            ))
        }
        defer { close(temporary) }
        let parent = try madeFolder(folderName, in: temporary, mayExist: true, near: mailTemporary)
        defer { close(parent) }
        let name = UUID().uuidString
        let draftFolder = try madeFolder(name, in: parent, mayExist: false, near: mailTemporary)
        defer { close(draftFolder) }
        let folder = mailTemporary.appendingPathComponent(folderName).appendingPathComponent(name, isDirectory: true)

        do {
            // One folder per file: a forward can carry the original's
            // `invoice.pdf` and the caller's own `invoice.pdf` side by side.
            var files: [URL] = []
            for (index, file) in staged.enumerated() {
                let slot = try madeFolder(String(index), in: draftFolder, mayExist: false, near: mailTemporary)
                defer { close(slot) }
                let fileName = file.lastPathComponent
                try copy(from: file.path, to: fileName, in: slot)
                files.append(folder.appendingPathComponent(String(index)).appendingPathComponent(fileName))
            }
            return AttachmentCopies(folder: folder, files: files)
        } catch {
            try? FileManager.default.removeItem(at: folder)
            throw error
        }
    }

    /// Attach `files` to an open message, and attach again any that Mail dropped.
    ///
    /// Mail autosaves an open message about five seconds after its last
    /// change, and then forgets the files attached to it (measured on macOS
    /// 27.3 on 2026-12-21). A busy Mail can take that long between two files,
    /// so the message is asked how many it still has. It keeps the ones
    /// attached last. `listed` is nil when Mail did not answer; the saved
    /// draft's read-back then says what is missing.
    static func attach(_ files: [URL], one: (URL) throws -> Void, listed: () -> Int?) rethrows {
        var attached = files
        var missing = files
        for _ in 0..<3 where !missing.isEmpty {
            for file in missing { try one(file) }
            let kept = min(listed() ?? attached.count, attached.count)
            missing = Array(attached.dropLast(kept))
            attached = attached.suffix(kept) + missing
        }
    }

    /// Remove this draft's copies.
    func remove() {
        if let folder { try? FileManager.default.removeItem(at: folder) }
    }

    /// Remove copies left behind by drafts whose outcome was unknown: all of
    /// them when the host starts, and those older than `age` seconds before
    /// each new draft. A `MailCTL` that is not a plain folder is left alone,
    /// and removing an entry never follows a symlink.
    static func sweep(in mailTemporary: URL = mailTemporaryDirectory(), olderThan age: TimeInterval = 0) {
        let fm = FileManager.default
        let parent = mailTemporary.appendingPathComponent(folderName, isDirectory: true)
        var info = stat()
        guard lstat(parent.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
              let names = try? fm.contentsOfDirectory(atPath: parent.path)
        else { return }
        let cutoff = Date().addingTimeInterval(-age)
        for name in names {
            let entry = parent.appendingPathComponent(name)
            let modified = (try? fm.attributesOfItem(atPath: entry.path))?[.modificationDate] as? Date
            if age <= 0 || (modified ?? .distantPast) < cutoff {
                try? fm.removeItem(at: entry)
            }
        }
    }

    /// Open `path` from "/" one component at a time, refusing a symlink at
    /// every step, so the descriptor is for the object that path names with
    /// no link anywhere in it. The caller closes it.
    static func openWithoutLinks(_ path: String, flags: Int32) throws -> Int32 {
        let parts = path.split(separator: "/").map(String.init)
        guard path.hasPrefix("/"), !parts.isEmpty, !parts.contains("."), !parts.contains("..") else {
            throw Refusal(message: "\(path) is not a plain absolute path.")
        }
        var current = open("/", O_RDONLY | O_DIRECTORY | O_CLOEXEC)
        var failure = errno
        for (index, part) in parts.enumerated() {
            guard current >= 0 else { break }
            let last = index == parts.count - 1
            let next = openat(current, part, (last ? flags : O_RDONLY | O_DIRECTORY) | O_NOFOLLOW | O_CLOEXEC)
            failure = errno
            close(current)
            current = next
        }
        guard current >= 0 else {
            throw Refusal(message: "\(path) could not be opened without following a link: \(String(cString: strerror(failure))).")
        }
        return current
    }

    /// Make (or, with `mayExist`, reuse) the folder `name` in `parent`, owned
    /// by this user and closed to others, and open it.
    private static func madeFolder(_ name: String, in parent: Int32, mayExist: Bool, near place: URL) throws -> Int32 {
        if mkdirat(parent, name, 0o700) != 0, !(mayExist && errno == EEXIST) {
            throw Refusal(message: (
                "MailCTL could not write to Apple Mail's temporary folder (\(place.path)): " +
                "\(String(cString: strerror(errno))). Check that MailCTL Capability Host can read ~/Library/Containers/com.apple.mail, through Choose Folders or Full Disk Access."
            ))
        }
        let folder = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        var info = stat()
        guard folder >= 0, fstat(folder, &info) == 0, info.st_uid == getuid() else {
            if folder >= 0 { close(folder) }
            throw Refusal(message: "MailCTL's folder in Apple Mail's temporary folder (\(place.path)) is not its own.")
        }
        return folder
    }

    /// Copy the staged file at `source` into a new file `name` in `folder`.
    private static func copy(from source: String, to name: String, in folder: Int32) throws {
        let refused = Refusal(message: "MailCTL attaches only files it staged itself, and \(name) is not one.")
        guard !name.isEmpty, name != ".", name != "..", !name.contains("/") else { throw refused }
        // Non-blocking, so a named pipe put in a file's place fails the type
        // check below instead of holding the host open until someone writes.
        let input = try openWithoutLinks(source, flags: O_RDONLY | O_NONBLOCK)
        defer { close(input) }
        var info = stat()
        guard fstat(input, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_uid == getuid(), info.st_nlink == 1
        else { throw refused }
        guard info.st_size <= largestFile else {
            throw Refusal(message: "\(name) is \(info.st_size) bytes; a draft attachment can be at most \(largestFile).")
        }
        let output = openat(folder, name, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard output >= 0 else {
            throw Refusal(message: "MailCTL could not copy \(name) for Mail: \(String(cString: strerror(errno))).")
        }
        defer { close(output) }
        var buffer = [UInt8](repeating: 0, count: 1 << 20)
        var copied: off_t = 0
        while true {
            let count = buffer.withUnsafeMutableBytes { read(input, $0.baseAddress, $0.count) }
            guard count >= 0 else { throw Refusal(message: "MailCTL could not read \(name).") }
            if count == 0 { break }
            copied += off_t(count)
            // The file was checked by size; one that grows while it is read
            // is not the file that was checked.
            guard copied <= largestFile else { throw refused }
            var written = 0
            while written < count {
                let step = buffer.withUnsafeBytes { write(output, $0.baseAddress! + written, count - written) }
                guard step > 0 else { throw Refusal(message: "MailCTL could not copy \(name) for Mail.") }
                written += step
            }
        }
    }
}
