import AppKit
import Darwin
import SwiftUI

// Foundation can abbreviate a resolved file URL back to a symlink. Keep the
// physical spelling for the backend, including the path shown during review.
func physicalDirectory(_ selection: URL?) -> String? {
    guard let selection, selection.isFileURL, !selection.path.contains("\0"),
          let buffer = selection.withUnsafeFileSystemRepresentation({ path in
              path.flatMap { realpath($0, nil) }
          }) else { return nil }
    defer { free(buffer) }
    var info = stat()
    guard stat(buffer, &info) == 0, info.st_mode & S_IFMT == S_IFDIR else { return nil }
    return String(validatingCString: buffer)
}

// The field editor owns in-progress keyboard input. An unfocused Accessibility
// edit can change the native control without a SwiftUI binding notification.
@MainActor
protocol ConnectionEditor: AnyObject {
    var enteredPath: String? { get }
    func replacePath(_ value: String)
}

final class ConnectionPathField: NSTextField, ConnectionEditor {
    private var changed: ((String) -> Void)?

    convenience init(draft: ConnectionDraft, isState: Bool) {
        self.init(string: isState ? draft.paths.state : draft.paths.executable)
        setAccessibilityLabel(isState ? "State directory" : "Harness executable")
        setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        setContentHuggingPriority(.defaultLow, for: .horizontal)
        cell?.isScrollable = true
        usesSingleLineMode = true
        if isState {
            draft.stateEditor = self
            changed = { [weak draft] value in
                if let draft, !draft.paths.state.utf8.elementsEqual(value.utf8) { draft.edit(state: value) }
            }
        } else {
            draft.executableEditor = self
            changed = { [weak draft] value in
                if let draft, !draft.paths.executable.utf8.elementsEqual(value.utf8) { draft.edit(executable: value) }
            }
        }
    }

    var enteredPath: String? {
        if let editor = currentEditor() as? NSTextView {
            return editor.hasMarkedText() ? nil : editor.string
        }
        return stringValue
    }

    override var stringValue: String {
        didSet { changed?(stringValue) }
    }

    func replacePath(_ value: String) {
        if let editor = currentEditor() as? NSTextView {
            editor.unmarkText()
            editor.string = value
        }
        stringValue = value
        NSAccessibility.post(element: self, notification: .valueChanged)
    }

    override func setAccessibilityValue(_ accessibilityValue: Any?) {
        guard isEnabled, isEditable, let value = accessibilityValue as? String else { return }
        replacePath(value)
        changed?(value)
    }

    override func textDidChange(_ notification: Notification) {
        super.textDidChange(notification)
        changed?(currentEditor()?.string ?? stringValue)
    }

    override func textDidEndEditing(_ notification: Notification) {
        super.textDidEndEditing(notification)
        changed?(stringValue)
    }
}

@MainActor
final class ConnectionDraft: ObservableObject {
    struct Paths: Equatable {
        var executable: String
        var state: String

        static func == (lhs: Self, rhs: Self) -> Bool {
            lhs.executable.utf8.elementsEqual(rhs.executable.utf8) && lhs.state.utf8.elementsEqual(rhs.state.utf8)
        }

        func destination() throws -> Destination {
            guard !executable.contains("\0"), !state.contains("\0") else { throw ReaderError("Invalid path.") }
            if state.isEmpty {
                return try Destination(client: CLI(path: executable, stateHome: ""), directory: nil)
            }
            var info = stat()
            guard state.hasPrefix("/"), let folder = physicalDirectory(URL(fileURLWithPath: state)),
                  stat(folder, &info) == 0, info.st_mode & S_IFMT == S_IFDIR else {
                throw ReaderError("Choose or create an accessible state directory.")
            }
            return try Destination(client: CLI(path: executable, stateHome: folder),
                                   directory: Directory(device: info.st_dev, inode: info.st_ino))
        }
    }

    struct Directory: Equatable {
        let device: dev_t
        let inode: ino_t
    }

    struct Destination: Equatable {
        let client: CLI
        let directory: Directory?
    }

    struct Verified {
        let id: UUID
        let destination: Destination
        var client: CLI { destination.client }
        let version: String
        let inventory: Inventory
    }

    weak var executableEditor: ConnectionEditor?
    weak var stateEditor: ConnectionEditor?
    @Published private(set) var paths: Paths
    @Published private(set) var invalidDirectory = false
    @Published private(set) var verified: Verified?
    @Published private(set) var failure: String?
    @Published private(set) var checking = false
    private var request: UUID?
    private var probe: Task<Void, Never>?

    init(path: String, state: String) {
        paths = Paths(executable: path, state: state)
    }

    func cancel() {
        request = nil
        probe?.cancel()
        probe = nil
        checking = false
        verified = nil
        failure = nil
    }

    func edit(executable: String) {
        cancel()
        paths.executable = executable
    }

    func edit(state: String) {
        cancel()
        invalidDirectory = false
        paths.state = state
    }

    func choose(executable: String) {
        executableEditor?.replacePath(executable)
        edit(executable: executable)
    }

    func choose(state: String?) {
        stateEditor?.replacePath(state ?? "")
        edit(state: state ?? "")
        invalidDirectory = state == nil
    }

    // A detached control, unfinished composition or missed notification is
    // never permission to use a previously verified pair.
    private func matchesEditors() -> Bool {
        guard !invalidDirectory, let executable = executableEditor?.enteredPath,
              let state = stateEditor?.enteredPath else {
            cancel()
            failure = "Finish editing both paths, then check the client again."
            return false
        }
        let current = Paths(executable: executable, state: state)
        guard current == paths else {
            cancel()
            paths = current
            failure = "The paths changed. Review both fields and check the client again."
            return false
        }
        return true
    }

    func checkClient() {
        cancel()
        guard matchesEditors() else { return }
        let id = UUID()
        request = id
        checking = true
        probe = Task {
            defer {
                if request == id {
                    checking = false
                    probe = nil
                    request = nil
                }
            }
            guard request == id, matchesEditors() else { return }
            do {
                let destination = try paths.destination()
                let build = try await destination.client.version()
                guard request == id, matchesEditors() else { return }
                let result = try await destination.client.inventory()
                guard request == id, matchesEditors() else { return }
                guard try paths.destination() == destination else { throw ReaderError("Destination changed.") }
                verified = Verified(id: id, destination: destination, version: build, inventory: result)
            } catch {
                guard request == id else { return }
                failure = "Cannot read Teams. Check the executable, state directory, permissions and client version."
            }
        }
    }

    func connect(_ id: UUID) -> Verified? {
        guard let result = verified, result.id == id, matchesEditors() else { return nil }
        cancel()
        do {
            guard try paths.destination() == result.destination else { throw ReaderError("Destination changed.") }
            try result.client.verifyClient()
            return result
        } catch {
            failure = "The client or state directory changed. Check the destination again."
            return nil
        }
    }
}

struct SetupDestination: Equatable {
    let client: CLI
    let version: String
}

/// Retain uncertain operations across sheet and window dismissal, never an unused helper.
@MainActor
final class SetupSession: ObservableObject {
    @Published private(set) var folder = ""
    @Published private(set) var snapshot: Checkout?
    @Published private(set) var review: SetupReview?
    @Published private(set) var unresolved: SetupReview?
    @Published private(set) var progress: String?
    @Published private(set) var message: String?
    @Published private(set) var lastRead: Date?
    @Published private(set) var writing = false
    @Published private(set) var recovered: String?
    private var source: SetupDestination?
    var recovery: SetupDestination? { unresolved == nil ? nil : source }

    // The original client is only a route to a specific unresolved receipt.
    func destination(connected: CLI?, version: String) -> SetupDestination? {
        if unresolved != nil { return recovery }
        guard recovered == nil, let connected else { return nil }
        return SetupDestination(client: connected, version: version)
    }

    private func clearCheckout() {
        source = nil
        folder = ""
        snapshot = nil
        lastRead = nil
    }

    func dismissSheet() {
        cancel()
        if unresolved == nil && !writing {
            clearCheckout()
            recovered = nil
        }
    }

    private var connection: TerminalControl?
    private var task: Task<Void, Never>?
    private var request = UUID()

    func cancel() {
        guard !writing else { return }
        request = UUID()
        task?.cancel()
        task = nil
        connection?.close()
        connection = nil
        progress = nil
        review = nil
        message = nil
    }

    func choose(directory: URL?, cli: CLI, version: String) {
        guard !writing, unresolved == nil, recovered == nil else { return }
        guard let path = physicalDirectory(directory) else {
            cancel()
            clearCheckout()
            message = "Cannot resolve this folder. Choose an existing, accessible Git checkout."
            return
        }
        choose(path, cli: cli, version: version)
    }

    func choose(_ path: String, cli: CLI, version: String) {
        guard !writing, unresolved == nil, recovered == nil else { return }
        cancel()
        clearCheckout()
        folder = path
        inspect(cli, version)
    }

    func inspect(_ cli: CLI, _ version: String) {
        guard recovered == nil, progress == nil, !folder.isEmpty else { return }
        if unresolved != nil && (source?.client != cli || source?.version != version) {
            message = "Check the receipt with the original client and state directory."
            return
        }
        cancel()
        let key = request
        let path = folder
        lastRead = nil
        progress = "Checking checkout and receipt"
        task = Task {
            do {
                let helper = try TerminalControl(cli: cli)
                defer { helper.close() }
                try await helper.connectSetup(version: version)
                if let lost = unresolved {
                    let receipt = try await helper.finishSetup(path, review: lost, readOnly: true)
                    guard request == key else { return }
                    guard receipt.state == .applied else {
                        throw ReaderError("The original operation is still pending.")
                    }
                    // Receipt recovery is terminal for this sheet. Never inspect a new
                    // destination or publish the old checkout as a fresh selection.
                    recovered = "Confirmed \(lost.reference) in \(cli.stateHome ?? "the default state directory")."
                    clearCheckout()
                    unresolved = nil
                    progress = nil
                    return
                }
                let value = try await helper.inspectCheckout(path)
                guard request == key else { return }
                source = SetupDestination(client: cli, version: version)
                snapshot = value
                lastRead = Date()
            } catch {
                guard request == key else { return }
                message = unresolved == nil ? error.localizedDescription :
                    "Result uncertain. Keep this checkout and client. Check again with the original owner."
            }
            if request == key { progress = nil }
        }
    }

    func preview(_ cli: CLI, _ version: String, action: SetupAction, value: String) {
        guard progress == nil, unresolved == nil, let snapshot, lastRead != nil,
              source?.client == cli, source?.version == version, snapshot.latest?.state != .pending else { return }
        cancel()
        let key = request
        let path = folder
        progress = "Validating files and roles"
        task = Task {
            do {
                let helper = try TerminalControl(cli: cli)
                var retained = false
                defer { if !retained { helper.close() } }
                try await helper.connectSetup(version: version)
                let plan = try await helper.prepareSetup(path, checkout: snapshot, action: action, value: value)
                guard request == key else { return }
                connection = helper
                retained = true
                review = plan
            } catch {
                guard request == key else { return }
                message = error.localizedDescription
            }
            if request == key { progress = nil }
        }
    }

    func confirm(on destination: SetupDestination) {
        guard progress == nil, recovered == nil, unresolved == nil,
              let helper = connection, let plan = review else { return }
        guard destination == source else {
            cancel()
            clearCheckout()
            message = "Connection changed. Choose the checkout and review again."
            return
        }
        writing = true
        progress = "Waiting for the exact setup receipt"
        review = nil
        connection = nil
        unresolved = plan
        lastRead = nil
        task = Task {
            defer {
                helper.close()
                writing = false
                progress = nil
            }
            do {
                let result = try await helper.finishSetup(folder, review: plan, readOnly: false)
                guard result.state == .applied else { throw ReaderError("Pending") }
                unresolved = nil
                message = "Applied \(plan.reference). Refresh to verify current state."
            } catch let refusal as SetupRefusal {
                unresolved = nil
                message = refusal.message
            } catch {
                message = "Result uncertain. Check the original receipt before doing anything else."
            }
        }
    }
}

struct Workspace: View {
    @Environment(\.dismiss) private var dismiss
    @ObservedObject var model: SetupSession
    @State private var preset = ""
    @State private var name = ""
    @State private var revision = ""
    @State private var exact = ""
    let destination: SetupDestination
    private var cli: CLI { destination.client }
    private var version: String { destination.version }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Label("Workspace setup", systemImage: "leaf").font(.title2.bold())
                Spacer()
                Text(version).foregroundStyle(.secondary)
            }
            ScrollView {
                VStack(alignment: .leading, spacing: 14) {
                    Text("Choose a Git checkout you trust. To start a separate workspace, choose or create its private state folder in Connection first.")
                    if model.review == nil {
                        destinationDetails
                    }
                    HStack {
                        Button("Choose checkout…") {
                            let panel = NSOpenPanel()
                            panel.canChooseFiles = false
                            panel.canChooseDirectories = true
                            panel.canCreateDirectories = false
                            if panel.runModal() == .OK {
                                preset = ""
                                name = ""
                                exact = ""
                                revision = ""
                                model.choose(directory: panel.url, cli: cli, version: version)
                            }
                        }.disabled(model.unresolved != nil || model.review != nil)
                        if !model.folder.isEmpty {
                            Button(model.unresolved == nil ? "Refresh checkout" : "Check original receipt") {
                                model.inspect(cli, version)
                            }.disabled(model.review != nil)
                        }
                    }.disabled(model.progress != nil)
                    if !model.folder.isEmpty {
                        Text(verbatim: model.folder).font(.callout.monospaced()).textSelection(.enabled)
                    }

                    if let progress = model.progress {
                        HStack {
                            ProgressView().controlSize(.small)
                            Text(progress)
                            if !model.writing { Button("Cancel read") { model.cancel() } }
                        }
                        Text("Each control reply has a 12 second deadline.").font(.caption)
                    }
                    if let message = model.message {
                        Label(message, systemImage: "info.circle").fixedSize(horizontal: false, vertical: true)
                    }
                    if let info = model.snapshot {
                        Divider()
                        if let date = model.lastRead {
                            Text("Checked \(date.formatted()). Refresh after external changes.").font(.caption)
                        } else {
                            Label("Stale snapshot • refresh required", systemImage: "clock")
                        }
                        Label(info.trusted ? "Codex trust recorded" : "Codex trust unverified",
                              systemImage: info.trusted ? "checkmark.shield" : "shield")
                        if !info.trusted {
                            Text("Open this exact folder in Codex to review trust there. Refresh here afterward. Setup never approves or launches an agent.")
                            Button("Reveal checkout in Finder") {
                                NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: model.folder)])
                            }
                        }
                        if let pending = model.unresolved {
                            Text("Awaiting \(pending.reference) • \(pending.ticket)").textSelection(.enabled)
                        }
                        if info.templates_limited == true {
                            Text("Some versions are unavailable in this list. Use an exact name@version up to 128 characters or the CLI for longer references.")
                        }
                        if let latest = info.latest {
                            Text("Last setup • \(latest.action.rawValue) • \(latest.state.rawValue)")
                        }
                        if info.latest?.state == .pending || model.unresolved != nil {
                            Label("Hold changes. Reconcile with the original owner.", systemImage: "pause.circle")
                        } else if let review = model.review {
                            reviewPanel(review)
                        } else {
                            choices(info).disabled(model.progress != nil || model.lastRead == nil)
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading).padding(4)
            }
            Divider()
            HStack {
                Text("Closing cancels unused reviews only.").font(.caption)
                Spacer()
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction).disabled(model.writing)
            }
        }
        .frame(minWidth: 440, idealWidth: 500, minHeight: 320, idealHeight: 480)
        .padding(20)
        .interactiveDismissDisabled(model.writing)
        .onChange(of: destination) {
            if model.unresolved == nil && model.recovered == nil { model.dismissSheet() }
        }
    }

    @ViewBuilder private func choices(_ info: Checkout) -> some View {
        if info.initialized {
            Text("Save this configuration as a private template").font(.headline)
            TextField("Template name", text: $name)
            Text("The name, @ and version must fit in 128 characters. Earlier versions are kept.")
            if info.templates_full == true {
                Text("The list is full. Use an existing name to save a new version.")
            }
            Button("Review template") { model.preview(cli, version, action: .save, value: name) }
                .disabled(name.isEmpty)
        } else {
            if info.templates_limited == true {
                TextField("Exact saved reference", text: $exact)
                Button("Review exact version") {
                    model.preview(cli, version, action: .initialize, value: exact)
                }.disabled(!exact.contains("@"))
            }
            Picker("Template", selection: $preset) {
                Text("Choose a template").tag("")
                ForEach(info.templates, id: \.self) { Text(verbatim: $0).tag($0) }
            }
            .onChange(of: preset) { revision = "" }
            if let head = preset.firstIndex(of: "@") {
                TextField("Earlier version (optional)", text: $revision)
                    .help("Leave blank for the exact version shown in the picker.")
                Button("Review initialization") {
                    let choice = revision.isEmpty ? preset : String(preset[...head]) + revision
                    model.preview(cli, version, action: .initialize, value: choice)
                }.disabled(!info.templates.contains(preset))
            } else {
                Button("Review initialization") { model.preview(cli, version, action: .initialize, value: preset) }
                .disabled(!info.templates.contains(preset))
            }
        }
    }

    @ViewBuilder private var destinationDetails: some View {
        Text(model.recovery == nil ? "Setup destination" : "Original destination • receipt only").font(.headline)
        Text(verbatim: "Client • \(cli.executable.path)").textSelection(.enabled)
        Text(verbatim: "State • \(cli.stateHome ?? "Default")").textSelection(.enabled)
    }

    @ViewBuilder private func reviewPanel(_ plan: SetupReview) -> some View {
        Label("Review \(plan.reference)", systemImage: "doc.text.magnifyingglass").font(.headline)
        destinationDetails
        Text(plan.action == .save ? "Copy portable files into your private library." :
                "Create the listed files under .harness and register this checkout.")
        Text("Roles • \(plan.roles.joined(separator: ", "))")
        Text("Files • \(plan.assets.joined(separator: ", "))")
        Text("Expires after two minutes. No automatic undo after confirmation.").font(.caption)
        HStack {
            Button("Cancel review") { model.cancel() }
            Button(plan.action == .save ? "Save version" : "Initialize checkout") { model.confirm(on: destination) }
                .buttonStyle(.borderedProminent)
        }
    }
}
