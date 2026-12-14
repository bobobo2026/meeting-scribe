import AppKit
import Foundation

enum ExportFileHelper {
    private static let allowedSessionIdRegex = try! NSRegularExpression(pattern: "^[A-Za-z0-9_-]{3,80}$")
    private static let maxRegisteredPaths = 200
    private static var registeredExportPaths: [String] = []
    private static let registryLock = NSLock()

    static var defaultDownloadsDir: URL {
        if let dir = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first {
            return dir
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Downloads", isDirectory: true)
    }

    static func isValidSessionId(_ sessionId: String) -> Bool {
        let range = NSRange(sessionId.startIndex..<sessionId.endIndex, in: sessionId)
        return allowedSessionIdRegex.firstMatch(in: sessionId, options: [], range: range) != nil
    }

    /// Strip any directory components, control chars, or traversal patterns so only a safe filename remains.
    static func sanitizeFilename(_ raw: String, fallback: String = "会议纪要.md") -> String {
        // Normalize both POSIX and Windows separators before taking last path component
        let normalized = raw.replacingOccurrences(of: "\\", with: "/")
        let lastComponent = normalized.split(separator: "/").last.map(String.init) ?? ""

        let forbidden = CharacterSet(charactersIn: "<>:\"/\\|?*")
            .union(.controlCharacters)
        let cleanedScalars = lastComponent.unicodeScalars.map { scalar -> Character in
            forbidden.contains(scalar) ? "_" : Character(scalar)
        }
        var name = String(cleanedScalars)
            .trimmingCharacters(in: .whitespacesAndNewlines)

        // Remove leading dots to avoid dotfiles or ".."
        while name.hasPrefix(".") {
            name.removeFirst()
        }
        name = name.trimmingCharacters(in: .whitespacesAndNewlines)

        if name.isEmpty || name == "." || name == ".." {
            return fallback
        }
        // Cap filename length cleanly while preserving extension
        if name.count > 120 {
            let ext = (name as NSString).pathExtension
            let stem = (name as NSString).deletingPathExtension
            let maxStem = max(16, 115 - ext.count)
            name = ext.isEmpty ? String(stem.prefix(120)) : "\(String(stem.prefix(maxStem))).\(ext)"
        }
        return name
    }

    /// Allocate a collision-free destination URL inside `directory`, appending " (1)", " (2)" if needed.
    static func uniqueDestinationURL(in directory: URL, filename: String) throws -> URL {
        let fm = FileManager.default
        try fm.createDirectory(at: directory, withIntermediateDirectories: true)
        let canonDir = directory.resolvingSymlinksInPath().standardizedFileURL

        let safeName = sanitizeFilename(filename)
        let nsName = safeName as NSString
        let ext = nsName.pathExtension
        let stem = ext.isEmpty ? safeName : nsName.deletingPathExtension

        func candidateURL(name: String) -> URL {
            canonDir.appendingPathComponent(name, isDirectory: false).standardizedFileURL
        }

        var candidate = candidateURL(name: safeName)
        var counter = 1
        while fm.fileExists(atPath: candidate.path) && counter < 1000 {
            let nextName = ext.isEmpty ? "\(stem) (\(counter))" : "\(stem) (\(counter)).\(ext)"
            candidate = candidateURL(name: nextName)
            counter += 1
        }
        if fm.fileExists(atPath: candidate.path) {
            let ts = Int(Date().timeIntervalSince1970)
            let nextName = ext.isEmpty ? "\(stem)_\(ts)" : "\(stem)_\(ts).\(ext)"
            candidate = candidateURL(name: nextName)
        }

        // Belt-and-suspenders containment guard against any path traversal
        guard candidate.deletingLastPathComponent().standardizedFileURL.path == canonDir.path else {
            throw NSError(
                domain: "MeetingScribe.Export",
                code: 400,
                userInfo: [NSLocalizedDescriptionKey: "非法导出文件名"]
            )
        }
        return candidate
    }

    static func registerExportedPath(_ path: String) {
        let canonical = URL(fileURLWithPath: path).resolvingSymlinksInPath().standardizedFileURL.path
        registryLock.lock()
        defer { registryLock.unlock() }
        registeredExportPaths.removeAll { $0 == canonical }
        registeredExportPaths.append(canonical)
        if registeredExportPaths.count > maxRegisteredPaths {
            registeredExportPaths.removeFirst(registeredExportPaths.count - maxRegisteredPaths)
        }
    }

    static func clearRegisteredPathsForTesting() {
        registryLock.lock()
        defer { registryLock.unlock() }
        registeredExportPaths.removeAll()
    }

    /// Strict security gate: allow revealing ONLY files that exist on disk AND are either
    /// inside `downloadsDir` (after symlink resolution) or explicitly recorded as exported in this session.
    static func isRevealAllowed(
        rawPath: String,
        downloadsDir: URL = defaultDownloadsDir
    ) -> URL? {
        let trimmed = rawPath.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !trimmed.contains("\0") else {
            return nil
        }
        let rawComponents = trimmed.replacingOccurrences(of: "\\", with: "/").split(separator: "/")
        if rawComponents.contains("..") {
            return nil
        }

        let fm = FileManager.default
        let candidate = URL(fileURLWithPath: trimmed)
        guard fm.fileExists(atPath: candidate.path) else {
            return nil
        }

        let resolvedTarget = candidate.resolvingSymlinksInPath().standardizedFileURL
        let resolvedDownloads = downloadsDir.resolvingSymlinksInPath().standardizedFileURL
        let downloadsPrefix = resolvedDownloads.path.hasSuffix("/")
            ? resolvedDownloads.path
            : resolvedDownloads.path + "/"

        if resolvedTarget.path.hasPrefix(downloadsPrefix) {
            return resolvedTarget
        }

        registryLock.lock()
        let allowed = registeredExportPaths.contains(resolvedTarget.path)
        registryLock.unlock()
        return allowed ? resolvedTarget : nil
    }

    static func folderDisplayName(for fileURL: URL, downloadsDir: URL = defaultDownloadsDir) -> String {
        let parent = fileURL.deletingLastPathComponent().resolvingSymlinksInPath().standardizedFileURL
        let dl = downloadsDir.resolvingSymlinksInPath().standardizedFileURL
        if parent.path == dl.path {
            return "下载"
        }
        return parent.lastPathComponent.isEmpty ? "下载" : parent.lastPathComponent
    }

    @discardableResult
    static func revealInFinder(rawPath: String, downloadsDir: URL = defaultDownloadsDir) -> Bool {
        guard let safeURL = isRevealAllowed(rawPath: rawPath, downloadsDir: downloadsDir) else {
            return false
        }
        NSWorkspace.shared.activateFileViewerSelecting([safeURL])
        return true
    }
}

func runExportSelfTest() -> Bool {
    let fm = FileManager.default
    let tmpRoot = fm.temporaryDirectory.appendingPathComponent("ms_export_selftest_\(UUID().uuidString)", isDirectory: true)
    let fakeDownloads = tmpRoot.appendingPathComponent("Downloads", isDirectory: true)
    let outsideDir = tmpRoot.appendingPathComponent("Outside", isDirectory: true)

    func check(_ cond: Bool, _ msg: String) throws {
        if !cond {
            throw NSError(domain: "MeetingScribe.SelfTest", code: 1, userInfo: [NSLocalizedDescriptionKey: msg])
        }
    }

    defer {
        ExportFileHelper.clearRegisteredPathsForTesting()
        try? fm.removeItem(at: tmpRoot)
    }

    do {
        try fm.createDirectory(at: fakeDownloads, withIntermediateDirectories: true)
        try fm.createDirectory(at: outsideDir, withIntermediateDirectories: true)

        // 1. Positive: direct write & collision deduplication
        let first = try ExportFileHelper.uniqueDestinationURL(in: fakeDownloads, filename: "周例会_纪要.md")
        try check(first.lastPathComponent == "周例会_纪要.md", "unexpected first filename: \(first.lastPathComponent)")
        try "# 第一份".write(to: first, atomically: true, encoding: .utf8)

        let second = try ExportFileHelper.uniqueDestinationURL(in: fakeDownloads, filename: "周例会_纪要.md")
        try check(second.lastPathComponent == "周例会_纪要 (1).md", "unexpected deduped filename: \(second.lastPathComponent)")
        try "# 第二份".write(to: second, atomically: true, encoding: .utf8)
        let firstContent = try String(contentsOf: first, encoding: .utf8)
        try check(firstContent == "# 第一份", "original file was overwritten")

        // 2. Negative: path traversal filename cannot escape Downloads
        let evil = try ExportFileHelper.uniqueDestinationURL(in: fakeDownloads, filename: "../../.ssh/authorized_keys")
        try check(
            evil.deletingLastPathComponent().standardizedFileURL.path == fakeDownloads.resolvingSymlinksInPath().standardizedFileURL.path,
            "traversal escaped Downloads"
        )
        try check(evil.lastPathComponent == "authorized_keys", "unexpected sanitized leaf")

        // 3. Negative: sessionId traversal blocked
        try check(!ExportFileHelper.isValidSessionId("../etc"), "sessionId .. not blocked")
        try check(!ExportFileHelper.isValidSessionId("rec/123"), "sessionId / not blocked")
        try check(ExportFileHelper.isValidSessionId("rec_20261214_170000"), "valid sessionId rejected")

        // 4. Positive + Negative: reveal allowlist & symlink escape blocked
        try check(ExportFileHelper.isRevealAllowed(rawPath: first.path, downloadsDir: fakeDownloads) != nil, "downloads file should be allowed")
        try check(ExportFileHelper.isRevealAllowed(rawPath: "/etc/hosts", downloadsDir: fakeDownloads) == nil, "/etc/hosts must be rejected")
        try check(ExportFileHelper.isRevealAllowed(rawPath: fakeDownloads.path + "/../Outside/secret.txt", downloadsDir: fakeDownloads) == nil, ".. reveal must be rejected")

        let outsideSecret = outsideDir.appendingPathComponent("secret.txt")
        try "secret".write(to: outsideSecret, atomically: true, encoding: .utf8)
        try check(ExportFileHelper.isRevealAllowed(rawPath: outsideSecret.path, downloadsDir: fakeDownloads) == nil, "outside file must be rejected")

        let symlinkEscape = fakeDownloads.appendingPathComponent("escape.txt")
        try fm.createSymbolicLink(at: symlinkEscape, withDestinationURL: outsideSecret)
        try check(ExportFileHelper.isRevealAllowed(rawPath: symlinkEscape.path, downloadsDir: fakeDownloads) == nil, "symlink escape must be rejected")

        // Registered exported file (e.g. chosen via Save As) is allowed
        ExportFileHelper.registerExportedPath(outsideSecret.path)
        try check(ExportFileHelper.isRevealAllowed(rawPath: outsideSecret.path, downloadsDir: fakeDownloads) != nil, "registered path should be allowed")

        print("Export self-test passed!")
        return true
    } catch {
        fputs("Export self-test failed: \(error)\n", stderr)
        return false
    }
}
