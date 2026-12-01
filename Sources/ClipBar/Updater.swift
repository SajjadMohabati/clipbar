import AppKit
import Foundation

struct ReleaseInfo: Equatable, Sendable {
    let version: String
    let tag: String
    let name: String
    let notes: String
    let htmlURL: URL
    let assetURL: URL?
    let assetName: String?
}

/// Checks GitHub Releases for newer macOS builds every few hours and performs one-click updates.
@MainActor
final class Updater: ObservableObject {
    static let shared = Updater()

    enum State: Equatable {
        case idle
        case checking
        case available
        case upToDate
        case updating
        case error
    }

    private static let repo = "SajjadMohabati/clipbar"
    private static let releasesAPI = URL(string: "https://api.github.com/repos/\(repo)/releases?per_page=20")!
    private static let releasesPage = URL(string: "https://github.com/\(repo)/releases")!
    private static let checkInterval: TimeInterval = 4 * 60 * 60 // 4 hours
    private static let initialDelay: TimeInterval = 15

    @Published private(set) var state: State = .idle
    @Published private(set) var available: ReleaseInfo?
    @Published private(set) var status: String = ""

    private var timer: Timer?
    private var initialTask: Task<Void, Never>?
    private var etag: String?

    var currentVersion: String {
        Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0.0.0"
    }

    private init() {}

    func start() {
        guard timer == nil else { return }
        let t = Timer(timeInterval: Self.checkInterval, repeats: true) { [weak self] _ in
            Task { @MainActor in
                if Settings.shared.autoCheckUpdates {
                    self?.checkNow(manual: false)
                }
            }
        }
        RunLoop.main.add(t, forMode: .common)
        timer = t
        initialTask = Task { [weak self] in
            try? await Task.sleep(for: .seconds(Self.initialDelay))
            guard !Task.isCancelled else { return }
            if Settings.shared.autoCheckUpdates {
                self?.checkNow(manual: false)
            }
        }
    }

    func stop() {
        timer?.invalidate()
        timer = nil
        initialTask?.cancel()
        initialTask = nil
    }

    func checkNow(manual: Bool = true) {
        guard state != .checking && state != .updating else { return }
        state = .checking
        status = "Checking for updates…"

        let current = currentVersion
        let savedETag = manual ? nil : etag

        Task {
            do {
                var request = URLRequest(url: Self.releasesAPI)
                request.timeoutInterval = 12
                request.setValue("application/vnd.github+json", forHTTPHeaderField: "Accept")
                request.setValue("ClipBar-macOS/\(current)", forHTTPHeaderField: "User-Agent")
                if let savedETag {
                    request.setValue(savedETag, forHTTPHeaderField: "If-None-Match")
                }

                let (data, response) = try await URLSession.shared.data(for: request)
                guard let http = response as? HTTPURLResponse else {
                    state = .error
                    status = "Couldn't check for updates."
                    return
                }
                if http.statusCode == 304 {
                    if let available {
                        state = .available
                        status = "Update available: v\(available.version)"
                    } else {
                        state = .upToDate
                        status = "ClipBar v\(current) is up to date."
                    }
                    return
                }
                guard (200..<300).contains(http.statusCode) else {
                    state = .error
                    status = "Couldn't check for updates (HTTP \(http.statusCode))."
                    return
                }
                if let newTag = http.value(forHTTPHeaderField: "ETag") {
                    etag = newTag
                }

                let releases = try JSONDecoder().decode([GitHubRelease].self, from: data)
                if let latest = Self.pickLatestMacRelease(from: releases),
                   Self.isNewer(latest.version, than: current) {
                    available = latest
                    state = .available
                    status = "Update available: v\(latest.version)"
                } else {
                    available = nil
                    state = .upToDate
                    status = "ClipBar v\(current) is up to date."
                }
            } catch {
                state = .error
                status = "Couldn't reach GitHub. Check your internet connection."
            }
        }
    }

    /// Downloads the release DMG/ZIP, replaces the running .app bundle if writable, and relaunches.
    func installUpdate() {
        guard let release = available else {
            checkNow(manual: true)
            return
        }
        guard state != .updating else { return }

        guard let assetURL = release.assetURL, let assetName = release.assetName else {
            NSWorkspace.shared.open(release.htmlURL)
            status = "Opened v\(release.version) download page."
            return
        }

        state = .updating
        status = "Downloading v\(release.version)…"
        let bundleURL = Bundle.main.bundleURL

        Task {
            do {
                let (downloadedTemp, _) = try await URLSession.shared.download(from: assetURL)
                let workDir = FileManager.default.temporaryDirectory
                    .appendingPathComponent("clipbar-update-\(UUID().uuidString)", isDirectory: true)
                try FileManager.default.createDirectory(at: workDir, withIntermediateDirectories: true)
                let localAsset = workDir.appendingPathComponent(assetName)
                try FileManager.default.moveItem(at: downloadedTemp, to: localAsset)

                status = "Installing v\(release.version)…"

                let canReplaceBundle = bundleURL.pathExtension == "app"
                    && FileManager.default.isWritableFile(atPath: bundleURL.deletingLastPathComponent().path)

                guard canReplaceBundle else {
                    // Open DMG/ZIP directly if running from a read-only location or dev build
                    NSWorkspace.shared.open(localAsset)
                    state = .available
                    status = "Opened v\(release.version) installer."
                    return
                }

                let installed = try await Task.detached(priority: .userInitiated) {
                    try Self.extractAndSwap(asset: localAsset, assetName: assetName, workDir: workDir, targetApp: bundleURL)
                }.value

                if installed {
                    try? FileManager.default.removeItem(at: workDir)
                    state = .upToDate
                    status = "Updated to v\(release.version)! Restarting…"
                    Self.relaunch(appURL: bundleURL)
                    NSApp.terminate(nil)
                } else {
                    NSWorkspace.shared.open(localAsset)
                    state = .available
                    status = "Opened v\(release.version) installer."
                }
            } catch {
                state = .error
                status = "Update failed. Opening download page…"
                NSWorkspace.shared.open(release.htmlURL)
            }
        }
    }

    // MARK: - Helpers

    nonisolated private static func extractAndSwap(
        asset: URL,
        assetName: String,
        workDir: URL,
        targetApp: URL
    ) throws -> Bool {
        let fm = FileManager.default
        let lower = assetName.lowercased()
        let stagedApp = workDir.appendingPathComponent("ClipBar.app", isDirectory: true)

        if lower.hasSuffix(".dmg") {
            let mountPoint = workDir.appendingPathComponent("mnt", isDirectory: true)
            try fm.createDirectory(at: mountPoint, withIntermediateDirectories: true)
            guard run("/usr/bin/hdiutil", ["attach", "-nobrowse", "-quiet", "-mountpoint", mountPoint.path, asset.path]) == 0 else {
                return false
            }
            defer { _ = run("/usr/bin/hdiutil", ["detach", "-quiet", mountPoint.path]) }

            let mountedApp = mountPoint.appendingPathComponent("ClipBar.app", isDirectory: true)
            guard fm.fileExists(atPath: mountedApp.path) else { return false }
            try fm.copyItem(at: mountedApp, to: stagedApp)
        } else if lower.hasSuffix(".zip") {
            let unzipDir = workDir.appendingPathComponent("unzip", isDirectory: true)
            try fm.createDirectory(at: unzipDir, withIntermediateDirectories: true)
            guard run("/usr/bin/ditto", ["-xk", asset.path, unzipDir.path]) == 0 else {
                return false
            }
            let extracted = unzipDir.appendingPathComponent("ClipBar.app", isDirectory: true)
            guard fm.fileExists(atPath: extracted.path) else { return false }
            try fm.moveItem(at: extracted, to: stagedApp)
        } else {
            return false
        }

        // Remove quarantine attribute if set, then atomically swap the .app bundle
        _ = run("/usr/bin/xattr", ["-dr", "com.apple.quarantine", stagedApp.path])
        let backup = targetApp.deletingLastPathComponent().appendingPathComponent("ClipBar.old.app")
        try? fm.removeItem(at: backup)
        do {
            try fm.moveItem(at: targetApp, to: backup)
            try fm.moveItem(at: stagedApp, to: targetApp)
            try? fm.removeItem(at: backup)
        } catch {
            if fm.fileExists(atPath: backup.path) && !fm.fileExists(atPath: targetApp.path) {
                try? fm.moveItem(at: backup, to: targetApp)
            }
            throw error
        }
        return true
    }

    nonisolated private static func run(_ executable: String, _ args: [String]) -> Int32 {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = args
        proc.standardOutput = Pipe()
        proc.standardError = Pipe()
        do {
            try proc.run()
            proc.waitUntilExit()
            return proc.terminationStatus
        } catch {
            return -1
        }
    }

    private static func relaunch(appURL: URL) {
        let pid = ProcessInfo.processInfo.processIdentifier
        let escaped = appURL.path.replacingOccurrences(of: "'", with: "'\\''")
        let script = "while kill -0 \(pid) 2>/dev/null; do sleep 0.1; done; open '\(escaped)'"
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/sh")
        proc.arguments = ["-c", script]
        try? proc.run()
    }

    static func parseVersion(_ text: String) -> [Int] {
        var cleaned = text.trimmingCharacters(in: .whitespacesAndNewlines)
        if cleaned.hasPrefix("v") || cleaned.hasPrefix("V") {
            cleaned.removeFirst()
        }
        let parts = cleaned.split(whereSeparator: { !$0.isNumber }).compactMap { Int($0) }
        return parts.isEmpty ? [0] : parts
    }

    static func isNewer(_ remote: String, than current: String) -> Bool {
        var r = parseVersion(remote)
        var c = parseVersion(current)
        let n = max(r.count, c.count)
        while r.count < n { r.append(0) }
        while c.count < n { c.append(0) }
        return r.lexicographicallyPrecedes(c) == false && r != c
    }

    private static func pickLatestMacRelease(from releases: [GitHubRelease]) -> ReleaseInfo? {
        var best: ReleaseInfo?
        for rel in releases where !rel.draft && !rel.prerelease {
            let tag = rel.tagName.trimmingCharacters(in: .whitespacesAndNewlines)
            guard tag.hasPrefix("v"), !tag.hasPrefix("linux-v") else { continue }
            let ver = String(tag.dropFirst())
            guard ver.contains(where: \.isNumber) else { continue }

            let preferredAsset = rel.assets.first {
                let lower = $0.name.lowercased()
                return lower.hasSuffix(".dmg") || lower.hasSuffix(".zip")
            }
            let info = ReleaseInfo(
                version: ver,
                tag: tag,
                name: rel.name ?? tag,
                notes: rel.body ?? "",
                htmlURL: URL(string: rel.htmlURL) ?? releasesPage,
                assetURL: preferredAsset.flatMap { URL(string: $0.browserDownloadURL) },
                assetName: preferredAsset?.name
            )
            if best == nil || isNewer(info.version, than: best!.version) {
                best = info
            }
        }
        return best
    }
}

private struct GitHubRelease: Decodable {
    let tagName: String
    let name: String?
    let body: String?
    let draft: Bool
    let prerelease: Bool
    let htmlURL: String
    let assets: [GitHubAsset]

    enum CodingKeys: String, CodingKey {
        case tagName = "tag_name"
        case name, body, draft, prerelease
        case htmlURL = "html_url"
        case assets
    }
}

private struct GitHubAsset: Decodable {
    let name: String
    let browserDownloadURL: String

    enum CodingKeys: String, CodingKey {
        case name
        case browserDownloadURL = "browser_download_url"
    }
}
