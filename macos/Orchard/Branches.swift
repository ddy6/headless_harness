import SwiftUI

private struct Twig: Shape {
    func path(in rect: CGRect) -> Path {
        var path = Path()
        path.move(to: CGPoint(x: 1, y: 0))
        path.addQuadCurve(
            to: CGPoint(x: rect.maxX, y: rect.maxY),
            control: CGPoint(x: 1, y: rect.maxY))
        return path
    }
}

struct Branches: View {
    @ObservedObject var model: Rehearsal
    let colors: Palette
    let small: Bool
    private var group: Grove.Group { model.current }
    private var collapsed: Bool { model.collapsed.contains(group.id) }
    private func branch(_ member: Grove.Leaf) -> some View {
        let picked = member == model.selected
        let symbol =
            member.parent != nil
            ? "book"
            : member.status == .archived
                ? "clock.arrow.circlepath" : member.alias == "review" ? "checkmark.seal" : "hammer"
        return Button {
            model.select(member)
        } label: {
            HStack(spacing: 8) {
                Image(systemName: symbol)
                    .font(.system(size: 14, weight: .medium))
                    .frame(width: 26, height: 26)
                    .background(Circle().fill(picked ? colors.card : colors.shade))
                VStack(alignment: .leading, spacing: 2) {
                    Text(member.role).fontWeight(.semibold)
                    Text(member.caption).font(.caption.monospaced()).foregroundStyle(colors.note)
                }
                Spacer(minLength: 0)
                Text(model.state(member)).font(.caption.weight(.medium))
                    .foregroundStyle(picked ? colors.leaf : colors.note)
            }.padding(.horizontal, small ? 7 : 11).padding(.vertical, 7)
                .tile(
                    picked ? colors.mint : colors.card, picked ? colors.leaf : colors.edge, selected: picked,
                    radius: 10
                )
                .contentShape(Rectangle())
        }.buttonStyle(.plain)
            .accessibilityLabel(
                "\(member.role), \(member.caption), \(model.state(member)), \(group.shortcut)\(member.parent == nil ? "":", child of engine")"
            )
            .accessibilityIdentifier("branch-\(member.id)")
            .accessibilityAddTraits(picked ? .isSelected : [])
            .contextMenu {
                Button("Inspect \(member.caption)") { model.select(member) }
                if let parent = member.parent, let root = group.members.first(where: { $0.id == parent }) {
                    Button("Inspect parent") { model.select(root) }
                }
            }
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                SmallTitle("Branches")
                Spacer()
                Button {
                    model.toggleChild()
                } label: {
                    Label(
                        collapsed ? "Show child" : "Hide child",
                        systemImage: collapsed ? "chevron.right" : "chevron.down"
                    )
                    .font(.caption)
                }.buttonStyle(.plain)
            }.foregroundStyle(colors.note).frame(minHeight: 23)
            branch(group.root)
            if !collapsed {
                HStack(spacing: 4) {
                    Twig().stroke(colors.leaf, style: StrokeStyle(lineWidth: 1.5, lineCap: .round))
                        .frame(width: 13, height: 28).offset(y: -14).accessibilityHidden(true)
                    branch(group.members[2])
                }.padding(.leading, small ? 4 : 12)
            }
            branch(group.members[1])
            branch(group.members[3])
            if let next = model.grove.routes[group.id],
                let peer = model.visible.first(where: { $0.id == next })
            {
                Button {
                    model.select(peer.root)
                } label: {
                    HStack {
                        Image(systemName: "arrow.turn.down.right")
                        Text("Requests review from \(peer.shortcut)").multilineTextAlignment(.leading)
                        Spacer(minLength: 0)
                        Image(systemName: "chevron.right")
                    }.font(.callout).padding(.vertical, 6).contentShape(Rectangle())
                }.foregroundStyle(colors.leaf).buttonStyle(.plain)
            }
        }
    }
}

struct Inspector: View {
    @ObservedObject var model: Rehearsal
    let colors: Palette
    let small: Bool
    private func detail(_ title: String, _ value: String) -> some View {
        GridRow(alignment: .firstTextBaseline) {
            Text(title).foregroundStyle(colors.note)
            Text(value).font(.system(.callout, design: .monospaced)).textSelection(.enabled).fixedSize(
                horizontal: false, vertical: true)
        }
    }
    var body: some View {
        let leaf = model.selected
        let team = model.current
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                SmallTitle("Inspector")
                Spacer()
                Label(
                    model.state(leaf),
                    systemImage: model.pending?.target == leaf
                        ? "questionmark.diamond"
                        : model.terminal(leaf) != nil
                            ? "play.circle.fill"
                            : leaf.status == .parked
                                ? "pause.circle" : leaf.status == .archived ? "archivebox" : "hourglass"
                )
                .font(.callout.bold()).foregroundStyle(colors.leaf)
            }
            Text(leaf.role).font(.system(size: small ? 21 : 26, weight: .medium, design: .serif))
            Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 6) {
                detail("Team", team.shortcut)
                detail("Seat", leaf.caption)
                detail("Lineage", leaf.lineage)
                if leaf.parent != nil { detail("Parent", team.root.caption) }
                detail("Terminal", model.terminal(leaf) ?? "None")
            }.font(.callout)
            Divider()
            if model.terminal(leaf) != nil {
                Button {
                    model.showTerminal(leaf)
                } label: {
                    Label("Focus terminal", systemImage: "terminal")
                }.buttonStyle(.borderedProminent).disabled(!model.allowsAction)
                Text("Return to this existing demo session.").font(.caption).foregroundStyle(colors.note)
            } else if leaf.status == .parked {
                Button("Review resume…") { model.inspectResume(leaf) }
                    .buttonStyle(.borderedProminent).disabled(!model.canResume(leaf))
                Text("Check the target before simulating a resume.").font(.caption).foregroundStyle(
                    colors.note)
            } else {
                Text(
                    leaf.parent == nil
                        ? "Archived generation. Read only."
                        : "Waiting for the parent to send a reading assignment."
                )
                .font(.callout).foregroundStyle(colors.note)
                Button(leaf.parent == nil ? "Inspect current engine" : "Inspect parent") {
                    model.select(team.root)
                }
            }
            if model.focus == leaf, let terminal = model.terminal(leaf) {
                VStack(alignment: .leading, spacing: 6) {
                    Text("› \(terminal)").font(.body.monospaced().bold())
                    Text("Connected to \(team.shortcut) · \(leaf.alias)").font(.caption.monospaced())
                    Button("Leave terminal") { model.dismissTerminal() }
                }.padding(9).frame(maxWidth: .infinity, alignment: .leading).tile(colors.shade, colors.edge)
            }
            if let receipt = model.receipts.first(where: { $0.target == leaf }) {
                Text("Resume receipt \(receipt.id.uuidString.prefix(8))").font(.caption.monospaced())
                    .textSelection(.enabled)
            }
        }.padding(small ? 12 : 16).frame(maxWidth: .infinity, alignment: .leading).tile(
            colors.card, colors.edge)
    }
}

struct ReviewSheet: View {
    @ObservedObject var model: Rehearsal
    let request: Rehearsal.Review
    var body: some View {
        let leaf = request.target
        VStack(alignment: .leading, spacing: 15) {
            Label("Resume parked review?", systemImage: "play.circle").font(.title2.bold())
            Text("Simulation only. Resume this generation once. No process will start.")
            Grid(alignment: .leading, verticalSpacing: 7) {
                GridRow {
                    Text("Team")
                    Text(model.grove.team(leaf.team)?.shortcut ?? "")
                }
                GridRow {
                    Text("Deployment")
                    Text(leaf.team)
                }
                GridRow {
                    Text("Lineage")
                    Text(leaf.lineage)
                }
                GridRow {
                    Text("Target")
                    Text(leaf.caption)
                }
                GridRow {
                    Text("Snapshot")
                    Text(String(request.revision))
                }
            }.font(.body.monospaced())
            if model.scenario == .lost { Text(model.scenario.explanation) }
            HStack {
                Button("Cancel") { model.cancel() }.keyboardShortcut(.cancelAction)
                Spacer()
                Button("Simulate resume") { model.confirm(request) }.buttonStyle(.borderedProminent)
                    .keyboardShortcut("r", modifiers: [.command, .shift])
                    .disabled(model.review != request)
            }
        }.padding(24).frame(width: 396)
    }
}
