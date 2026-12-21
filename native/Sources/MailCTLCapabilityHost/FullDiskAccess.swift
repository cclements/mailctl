import AppKit
import Foundation

/// Whether this process can read Apple Mail's data, and through which grant.
///
/// macOS gives the host that access in one of two ways. Full Disk Access
/// ("Bypass System Protections" on macOS 27.3) covers everything. From macOS
/// 27.3, "Choose Folders" grants single folders instead, and MailCTL needs
/// three: ~/Library/Mail, ~/Library/Accounts and Mail's container.
enum FullDiskAccess {
    /// On macOS 27.3 these open Privacy & Security, one level above Full Disk
    /// Access; earlier versions open Full Disk Access itself.
    static let settingsURLs = [
        "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_AllFiles",
        "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
    ]

    /// The fix every "cannot read Mail" error carries. Keep it in step with
    /// FULL_DISK_ACCESS_FIX in mailctl/engine/errors.py.
    static let fix =
        "In System Settings → Privacy & Security, give MailCTL Capability Host access to Mail's data: " +
        "on macOS 27.3 and later, Choose Folders for ~/Library/Mail, ~/Library/Accounts and " +
        "~/Library/Containers/com.apple.mail; on any macOS, Full Disk Access. " +
        "Then `mailctl permissions restart-host`. Never grant either to Terminal or Python."

    /// "authorized" when the host can read Mail's store at all, by either grant.
    /// The name predates Choose Folders; `folders()` says which folders.
    /// Never uses osascript or Mail automation.
    static func status() -> String {
        if canReadProtectedFile(Paths.envelopeIndex()) { return "authorized" }
        if canReadProtectedFile(Paths.accountsDatabase()) { return "authorized" }
        if canReadProtectedFile(tccDatabase()) { return "authorized" }
        if canListProtectedDirectory(Paths.mailRoot()) { return "authorized" }
        return "denied"
    }

    static func storeProbe() -> [String: Any] {
        let fda = status()
        let envelope = Paths.envelopeIndex()
        let accounts = Paths.accountsDatabase()
        let envelopeExists = FileManager.default.fileExists(atPath: envelope.path)
        let accountsExists = FileManager.default.fileExists(atPath: accounts.path)
        let envelopeReadable = canReadProtectedFile(envelope)
        let accountsReadable = canReadProtectedFile(accounts)
        return [
            "version": "V10",
            "root": Paths.mailRoot().path,
            "readable": envelopeReadable,
            "envelopeIndexExists": envelopeExists,
            "envelopeIndexReadable": envelopeReadable,
            "accountsDatabaseExists": accountsExists,
            "accountsDatabaseReadable": accountsReadable,
            "fullDiskAccess": fda,
        ]
    }

    /// Each folder MailCTL reads, "authorized" or "denied".
    static func folders() -> [String: String] {
        let mail = canReadProtectedFile(Paths.envelopeIndex()) || canListProtectedDirectory(Paths.mailRoot())
        let accounts = canReadProtectedFile(Paths.accountsDatabase())
        // From 27.3, Mail's container is a folder Choose Folders grants, and
        // without the grant macOS refuses quietly (measured on 27.3). Before
        // 27.3 only Full Disk Access opens it, and touching it without a
        // grant could make macOS ask about another app's data, so it is
        // probed only once another folder shows the host holds access.
        let probeContainer = ProcessInfo.processInfo.isOperatingSystemAtLeast(
            OperatingSystemVersion(majorVersion: 27, minorVersion: 3, patchVersion: 0)
        ) || mail || accounts
        let container = probeContainer && canListProtectedDirectory(Paths.mailContainerData())
        return [
            "mail": mail ? "authorized" : "denied",
            "accounts": accounts ? "authorized" : "denied",
            "mailContainer": container ? "authorized" : "denied",
        ]
    }

    /// The `permissions` object every status answer carries. `access` is
    /// "fullDiskAccess" when the host can read the system TCC.db, which only
    /// Full Disk Access opens; "folders" when all three folders are granted
    /// without it; otherwise "partial" or "none".
    static func permissions() -> [String: Any] {
        let folders = folders()
        let granted = folders.values.filter { $0 == "authorized" }.count
        let access: String
        if canReadProtectedFile(tccDatabase()) {
            access = "fullDiskAccess"
        } else if granted == folders.count {
            access = "folders"
        } else {
            access = granted > 0 ? "partial" : "none"
        }
        return ["fullDiskAccess": status(), "access": access, "folders": folders]
    }

    @discardableResult
    static func openSettings() -> Bool {
        for raw in settingsURLs {
            if let url = URL(string: raw), NSWorkspace.shared.open(url) {
                return true
            }
        }
        return false
    }

    /// The system privacy database: Full Disk Access opens it, and no Choose
    /// Folders grant covers it. The per-user TCC.db can't stand in: on
    /// Federico's Macs (27.2.1 and 27.3) it doesn't exist at all.
    private static func tccDatabase() -> URL {
        URL(fileURLWithPath: "/Library/Application Support/com.apple.TCC/TCC.db")
    }

    private static func canReadProtectedFile(_ url: URL) -> Bool {
        do {
            let handle = try FileHandle(forReadingFrom: url)
            defer { try? handle.close() }
            _ = try handle.read(upToCount: 1)
            return true
        } catch {
            return false
        }
    }

    private static func canListProtectedDirectory(_ url: URL) -> Bool {
        guard let entries = try? FileManager.default.contentsOfDirectory(
            at: url,
            includingPropertiesForKeys: nil,
            options: []
        ) else { return false }
        return !entries.isEmpty
    }
}
