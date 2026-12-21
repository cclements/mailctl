import CryptoKit
import Darwin
import Foundation
import Security

struct VerifiedHost {
    let appPath: String
    let runtimePath: String
}

func signingCDHash(_ code: SecStaticCode) -> Data? {
    var information: CFDictionary?
    guard SecCodeCopySigningInformation(
        code,
        SecCSFlags(rawValue: kSecCSSigningInformation),
        &information
    ) == errSecSuccess,
          let information,
          let value = (information as NSDictionary)[kSecCodeInfoUnique] as? Data,
          value.count == 20
    else { return nil }
    return value
}

func runningCDHash() -> Data? {
    var dynamicCode: SecCode?
    guard SecCodeCopySelf([], &dynamicCode) == errSecSuccess,
          let dynamicCode
    else { return nil }
    let dynamicAsStatic = unsafeBitCast(dynamicCode, to: SecStaticCode.self)
    return signingCDHash(dynamicAsStatic)
}

// Capture the launched identity before any on-disk bundle can be replaced.
let launchedCDHash = runningCDHash()

func canonicalPath(_ url: URL) -> String? {
    url.withUnsafeFileSystemRepresentation { suppliedPath in
        guard let suppliedPath,
              let resolvedPath = Darwin.realpath(suppliedPath, nil)
        else { return nil }
        defer { free(resolvedPath) }
        return String(cString: resolvedPath)
    }
}

func verifiedRunningHost() -> VerifiedHost? {
    guard let runningHash = launchedCDHash,
          Bundle.main.bundleIdentifier == MailCTLInfo.bundleIdentifier,
          let canonicalAppPath = canonicalPath(Bundle.main.bundleURL),
          URL(fileURLWithPath: canonicalAppPath).lastPathComponent == MailCTLInfo.hostAppName
    else { return nil }
    let canonicalApp = URL(fileURLWithPath: canonicalAppPath, isDirectory: true)
    var staticCode: SecStaticCode?
    guard SecStaticCodeCreateWithPath(canonicalApp as CFURL, [], &staticCode) == errSecSuccess,
          let staticCode
    else { return nil }
    let validationFlags = SecCSFlags(rawValue:
        kSecCSCheckAllArchitectures | kSecCSStrictValidate | kSecCSCheckNestedCode
    )
    guard SecStaticCodeCheckValidity(staticCode, validationFlags, nil) == errSecSuccess,
          signingCDHash(staticCode) == runningHash,
          let resourceURL = Bundle.main.resourceURL,
          let resourcePath = canonicalPath(resourceURL)
    else { return nil }
    let runtimeURL = URL(fileURLWithPath: resourcePath, isDirectory: true)
        .appendingPathComponent("CapabilityRuntime", isDirectory: true)
    guard let runtimePath = canonicalPath(runtimeURL),
          runtimePath == runtimeURL.path
    else { return nil }
    var isDirectory: ObjCBool = false
    guard FileManager.default.fileExists(atPath: runtimePath, isDirectory: &isDirectory),
          isDirectory.boolValue
    else { return nil }
    return VerifiedHost(appPath: canonicalAppPath, runtimePath: runtimePath)
}

func resourceText(_ name: String) -> String? {
    guard let url = Bundle.main.url(forResource: name, withExtension: nil),
          let value = try? String(contentsOf: url, encoding: .utf8)
    else { return nil }
    let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

/// What a root-owned runtime file looked like when its hash last matched. Only
/// root can change such a file, and a change moves at least one of these, so a
/// file with the same stamp is not hashed again. That took about 55 ms a read.
private struct FileStamp: Equatable {
    let device: dev_t, inode: ino_t, size: off_t
    let modified: timespec, changed: timespec

    init(_ metadata: stat) {
        device = metadata.st_dev
        inode = metadata.st_ino
        size = metadata.st_size
        modified = metadata.st_mtimespec
        changed = metadata.st_ctimespec
    }

    static func == (a: FileStamp, b: FileStamp) -> Bool {
        a.device == b.device && a.inode == b.inode && a.size == b.size
            && a.modified.tv_sec == b.modified.tv_sec && a.modified.tv_nsec == b.modified.tv_nsec
            && a.changed.tv_sec == b.changed.tv_sec && a.changed.tv_nsec == b.changed.tv_nsec
    }
}

/// Stamps of the files this process has hashed. The host runs one read at a
/// time, so the lock only records that; it is never contended.
private let verifiedLock = NSLock()
private nonisolated(unsafe) var verifiedFiles: [String: FileStamp] = [:]

/// The interpreter of the protected runtime whose manifest hashes to `digest`.
func protectedPython(manifestDigest digest: String) -> URL {
    URL(fileURLWithPath: "/Library/MailCTL/Python/\(digest)/bin/python3.13")
}

// A portable release carries its interpreter and an exact manifest. Installation
// copies it to a content-addressed root-owned directory before the host uses it.
// A read checks that copy again: every entry is still the root-owned, unwritable
// file the manifest names, and its contents are hashed again if it has changed.
//
// Returns the interpreter to run, built from the digest of the manifest this
// call checked. Callers use it, never a second read of the app's path file.
@discardableResult
func installPackagedPython(host: VerifiedHost, install: Bool = true) throws -> URL {
    func requireAdministrator() throws {
        guard install && geteuid() == 0 else {
            throw NSError(domain: "MailCTL", code: 77, userInfo: [NSLocalizedDescriptionKey: "Installing the protected Python runtime requires administrator authorization."])
        }
    }
    let fm = FileManager.default
    let app = URL(fileURLWithPath: host.appPath)
    let manifestURL = app.appendingPathComponent("Contents/Resources/python-manifest.json")
    let manifestData = try Data(contentsOf: manifestURL)
    let digest = SHA256.hash(data: manifestData).map { String(format: "%02x", $0) }.joined()
    guard let entries = try JSONSerialization.jsonObject(with: manifestData) as? [String: [String: Any]],
          !entries.isEmpty,
          resourceText("mailctl-capability-python-path") == protectedPython(manifestDigest: digest).path
    else { throw NSError(domain: "MailCTL", code: 65) }
    let python = protectedPython(manifestDigest: digest)
    let source = app.appendingPathComponent("Contents/Resources/Python", isDirectory: true)
    verifiedLock.lock()
    defer { verifiedLock.unlock() }
    func checkTree(_ root: URL, requireRoot: Bool) throws {
        var rootMetadata = stat()
        guard canonicalPath(root) == root.path,
              lstat(root.path, &rootMetadata) == 0, rootMetadata.st_mode & S_IFMT == S_IFDIR,
              !requireRoot || (rootMetadata.st_uid == 0 && rootMetadata.st_mode & 0o022 == 0 && hasNoWritableACL(root.path)),
              let walker = fm.enumerator(at: root, includingPropertiesForKeys: nil)
        else { throw NSError(domain: "MailCTL", code: 65) }
        var found = Set<String>()
        for case let path as URL in walker {
            let name = String(path.path.dropFirst(root.path.count + 1))
            guard let entry = entries[name],
                  !name.isEmpty, !name.split(separator: "/").contains("..")
            else { throw NSError(domain: "MailCTL", code: 65) }
            var metadata = stat()
            guard lstat(path.path, &metadata) == 0,
                  !requireRoot || (metadata.st_uid == 0 && (metadata.st_mode & S_IFMT == S_IFLNK || metadata.st_mode & 0o022 == 0) && hasNoWritableACL(path.path))
            else { throw NSError(domain: "MailCTL", code: 65) }
            switch entry["type"] as? String {
            case "file":
                guard metadata.st_mode & S_IFMT == S_IFREG,
                      (metadata.st_mode & 0o111 != 0) == (entry["executable"] as? Bool == true)
                else { throw NSError(domain: "MailCTL", code: 65) }
                // A stamp is trusted only for a root-owned file on a read.
                // Installation hashes everything, whatever it has seen before.
                let stamp = FileStamp(metadata)
                if install || !requireRoot || verifiedFiles[path.path] != stamp {
                    verifiedFiles[path.path] = nil
                    guard SHA256.hash(data: try Data(contentsOf: path)).map({ String(format: "%02x", $0) }).joined() == entry["sha256"] as? String
                    else { throw NSError(domain: "MailCTL", code: 65) }
                    if requireRoot { verifiedFiles[path.path] = stamp }
                }
            case "directory":
                guard metadata.st_mode & S_IFMT == S_IFDIR else { throw NSError(domain: "MailCTL", code: 65) }
            case "symlink":
                guard metadata.st_mode & S_IFMT == S_IFLNK,
                      try fm.destinationOfSymbolicLink(atPath: path.path) == entry["target"] as? String,
                      let resolved = canonicalPath(path), resolved.hasPrefix(root.path + "/")
                else { throw NSError(domain: "MailCTL", code: 65) }
            default: throw NSError(domain: "MailCTL", code: 65)
            }
            found.insert(name)
        }
        guard found == Set(entries.keys) else { throw NSError(domain: "MailCTL", code: 65) }
    }
    // Only installation reads the app's copy. A hosted read runs the root-owned
    // copy checked below, and both callers have just validated the app's seal,
    // which covers these same files. Hashing them again cost every read ~85 ms.
    if install { try checkTree(source, requireRoot: false) }
    // Every ancestor is fixed, root-owned and unwritable by ordinary users.
    for path in ["/Library", "/Library/MailCTL", "/Library/MailCTL/Python"] {
        if !fm.fileExists(atPath: path) {
            try requireAdministrator()
            try fm.createDirectory(atPath: path, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o755])
        }
        var metadata = stat()
        guard lstat(path, &metadata) == 0, metadata.st_mode & S_IFMT == S_IFDIR,
              metadata.st_uid == 0, metadata.st_mode & 0o022 == 0,
              canonicalPath(URL(fileURLWithPath: path)) == path, hasNoWritableACL(path)
        else { throw NSError(domain: "MailCTL", code: 65) }
    }
    let destination = URL(fileURLWithPath: "/Library/MailCTL/Python/\(digest)", isDirectory: true)
    if fm.fileExists(atPath: destination.path) {
        try checkTree(destination, requireRoot: true)
        if install { print("Protected Python runtime already installed.") }
        return python
    }
    try requireAdministrator()
    let staging = destination.deletingLastPathComponent().appendingPathComponent(".stage-\(UUID().uuidString)")
    // Made root-owned and closed to everyone else before anything goes in,
    // so no other process can open, swap, or keep a handle on a staged file
    // while its owner and mode are set. Opened only once it is sealed.
    guard mkdir(staging.path, 0o700) == 0 else { throw NSError(domain: "MailCTL", code: 65) }
    defer { try? fm.removeItem(at: staging) }
    for name in try fm.contentsOfDirectory(atPath: source.path) {
        try fm.copyItem(at: source.appendingPathComponent(name), to: staging.appendingPathComponent(name))
    }
    try sealStagedRuntime(staging, entries: entries, owner: 0, group: 0)
    guard lchown(staging.path, 0, 0) == 0 else { throw NSError(domain: "MailCTL", code: 65) }
    // Verify the copied bytes, including symlink containment and no extra
    // files, while the folder is still closed; then open it and publish.
    try checkTree(staging, requireRoot: true)
    guard fchmodat(AT_FDCWD, staging.path, 0o755, AT_SYMLINK_NOFOLLOW) == 0 else {
        throw NSError(domain: "MailCTL", code: 65)
    }
    try fm.moveItem(at: staging, to: destination)
    print("Installed protected Python runtime: \(destination.path)")
    return python
}

/// Give each entry of a staged runtime the owner and mode its manifest calls
/// for, in a folder no one else can enter.
///
/// The type on disk decides, and it must be the manifest's type: a symlink
/// where the manifest says "file" stops the step before anything is changed
/// through it. Owner and mode are set without following a symlink. Entries
/// go in name order, so each folder is checked before anything inside it,
/// and an entry is accepted only inside a folder the manifest lists: no path
/// used here crosses a symlink.
func sealStagedRuntime(_ root: URL, entries: [String: [String: Any]], owner: uid_t, group: gid_t) throws {
    func refuse() -> NSError { NSError(domain: "MailCTL", code: 65) }
    for name in entries.keys.sorted() {
        let parts = name.split(separator: "/", omittingEmptySubsequences: false)
        let parent = parts.dropLast().joined(separator: "/")
        guard let entry = entries[name], let type = entry["type"] as? String,
              !parts.contains(where: { $0.isEmpty || $0 == "." || $0 == ".." }),
              parent.isEmpty || entries[parent]?["type"] as? String == "directory"
        else { throw refuse() }
        let path = root.appendingPathComponent(name).path
        var metadata = stat()
        guard lstat(path, &metadata) == 0 else { throw refuse() }
        let onDisk: String
        switch metadata.st_mode & S_IFMT {
        case S_IFREG: onDisk = "file"
        case S_IFDIR: onDisk = "directory"
        case S_IFLNK: onDisk = "symlink"
        default: throw refuse()
        }
        guard onDisk == type, lchown(path, owner, group) == 0 else { throw refuse() }
        if type != "symlink" {
            let mode: mode_t = type == "directory" || entry["executable"] as? Bool == true ? 0o755 : 0o644
            guard fchmodat(AT_FDCWD, path, mode, AT_SYMLINK_NOFOLLOW) == 0 else { throw refuse() }
        }
    }
}

/// True unless an access-control entry lets someone other than the owner change
/// `path`. Mode bits alone do not prove a root-owned file is unwritable: an
/// `allow write` entry overrides them. Entries that deny, or that allow only
/// reading, change nothing here and are common (`everyone deny delete`).
func hasNoWritableACL(_ path: String) -> Bool {
    errno = 0
    guard let acl = acl_get_link_np(path, ACL_TYPE_EXTENDED) else {
        // No entries at all. A missing path says the same, so callers `lstat` first.
        return errno == ENOENT
    }
    defer { acl_free(UnsafeMutableRawPointer(acl)) }
    let writes = [
        ACL_WRITE_DATA, ACL_APPEND_DATA, ACL_DELETE, ACL_DELETE_CHILD,
        ACL_WRITE_ATTRIBUTES, ACL_WRITE_EXTATTRIBUTES, ACL_WRITE_SECURITY, ACL_CHANGE_OWNER,
    ]
    var entry: acl_entry_t?
    var next = ACL_FIRST_ENTRY.rawValue
    while acl_get_entry(acl, next, &entry) == 0, let current = entry {
        next = ACL_NEXT_ENTRY.rawValue
        var tag = ACL_UNDEFINED_TAG
        var permissions: acl_permset_t?
        guard acl_get_tag_type(current, &tag) == 0,
              acl_get_permset(current, &permissions) == 0,
              let permissions
        else { return false }
        if tag == ACL_EXTENDED_ALLOW, writes.contains(where: { acl_get_perm_np(permissions, $0) == 1 }) {
            return false
        }
    }
    return true
}
