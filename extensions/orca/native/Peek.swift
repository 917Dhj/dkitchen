import AppKit
import SwiftUI

struct Snapshot: Decodable {
    struct Row: Decodable {
        let name, detail, state, tone: String
        let heartbeat: TimeInterval?

        func heartbeatText(at date: Date) -> String {
            guard let heartbeat else { return "暂无心跳" }
            let age = max(0, Int(date.timeIntervalSince1970 - heartbeat))
            if age < 60 { return "心跳 \(age) 秒前" }
            if age < 3600 { return "心跳 \(age / 60) 分钟前" }
            return "心跳 \(age / 3600) 小时前"
        }

        var color: Color {
            switch tone {
            case "success": return mintInk
            case "working": return .blue
            case "waiting", "warning": return amberInk
            case "danger": return .red
            default: return .secondary
            }
        }
    }

    struct Ticket: Decodable {
        let number: Int
        let title: String
    }

    struct Project: Decodable {
        let repo, name: String
        let waiting: [Ticket]?
    }

    struct Activity: Decodable {
        enum Kind: String, Decodable {
            case claimed, blocked, done, pass, changes, closed, reopened

            var label: (title: String, icon: String, color: Color) {
                switch self {
                case .claimed: return ("已认领工单", "person.crop.circle.badge.checkmark", .secondary)
                case .blocked: return ("报告受阻", "exclamationmark.circle", amberInk)
                case .done: return ("报告完成", "checkmark.bubble", .blue)
                case .pass: return ("工单核查通过", "checkmark.circle", .blue)
                case .changes: return ("核查要求修改", "pencil.circle", amberInk)
                case .closed: return ("工单已关闭", "checkmark.circle.fill", .blue)
                case .reopened: return ("工单已重开", "arrow.counterclockwise.circle", .secondary)
                }
            }

            var action: String { label.title.replacingOccurrences(of: "工单", with: "") }
        }

        let repo, project, role: String
        let number, at: Int
        let kind: Kind
        let title, shortTitle: String?

        var task: String? {
            [shortTitle, title].compactMap { $0 }.first { !$0.isEmpty }
        }

        func relativeTime(at date: Date) -> String {
            let age = max(0, Int(date.timeIntervalSince1970) - at)
            if age < 60 { return "刚刚" }
            if age < 3600 { return "\(age / 60) 分钟前" }
            if age < 86400 { return "\(age / 3600) 小时前" }
            return "\(age / 86400) 天前"
        }
    }

    let show: Bool
    let stamp, summary: String
    let rows: [Row]
    let projects: [Project]
    let activities: [Activity]
    let activityPartial: Bool
    let error, notice: String?

    var count: Int { projects.reduce(0) { $0 + ($1.waiting?.count ?? 0) } }
    var unavailable: String? {
        if projects.isEmpty { return "待回应工单暂不可用" }
        let missing = projects.filter { $0.waiting == nil }.map(\.name)
        guard !missing.isEmpty else { return nil }
        return "\(missing.joined(separator: "、")) 的待回应工单暂不可用"
    }

    var breakdown: String {
        projects.compactMap { project in
            guard let tickets = project.waiting, !tickets.isEmpty else { return nil }
            return "\(project.name) \(tickets.count)"
        }.joined(separator: "  ·  ")
    }
}

func issueURL(_ repo: String, _ number: Int) -> URL? {
    guard number > 0,
        repo.wholeMatch(of: /[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\/[A-Za-z0-9_.-]+/) != nil,
        !repo.hasSuffix("/."), !repo.hasSuffix("/..")
    else { return nil }
    return URL(string: "https://github.com/\(repo)/issues/\(number)")
}

let mintInk = Color(
    nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(red: 0.30, green: 0.85, blue: 0.55, alpha: 1)
            : NSColor(red: 0.02, green: 0.46, blue: 0.23, alpha: 1)
    })
let amberInk = Color(
    nsColor: NSColor(name: nil) { appearance in
        appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor.systemOrange
            : NSColor(red: 0.66, green: 0.36, blue: 0.02, alpha: 1)
    })

let width: CGFloat = 410
let arrow: CGFloat = 9

struct Bubble: Shape {
    var tip: CGFloat
    func path(in rect: CGRect) -> Path {
        var p = Path()
        let r: CGFloat = 15
        let x = rect.maxX
        let y = rect.maxY - arrow
        p.move(to: CGPoint(x: r, y: 0))
        p.addLine(to: CGPoint(x: x - r, y: 0))
        p.addQuadCurve(to: CGPoint(x: x, y: r), control: CGPoint(x: x, y: 0))
        p.addLine(to: CGPoint(x: x, y: y - r))
        p.addQuadCurve(to: CGPoint(x: x - r, y: y), control: CGPoint(x: x, y: y))
        p.addLine(to: CGPoint(x: tip + 11, y: y))
        p.addCurve(
            to: CGPoint(x: tip, y: y + arrow), control1: CGPoint(x: tip + 7, y: y),
            control2: CGPoint(x: tip + 2, y: y + arrow))
        p.addCurve(
            to: CGPoint(x: tip - 11, y: y), control1: CGPoint(x: tip - 2, y: y + arrow),
            control2: CGPoint(x: tip - 7, y: y))
        p.addLine(to: CGPoint(x: r, y: y))
        p.addQuadCurve(to: CGPoint(x: 0, y: y - r), control: CGPoint(x: 0, y: y))
        p.addLine(to: CGPoint(x: 0, y: r))
        p.addQuadCurve(to: CGPoint(x: r, y: 0), control: CGPoint(x: 0, y: 0))
        p.closeSubpath()
        return p
    }
}

struct Chef: View {
    var body: some View {
        Canvas { context, _ in
            var outline = Path()
            outline.move(to: CGPoint(x: 6, y: 10))
            outline.addLine(to: CGPoint(x: 6, y: 8))
            outline.addArc(center: CGPoint(x: 6, y: 5), radius: 3, startAngle: .degrees(90),
                endAngle: .degrees(299), clockwise: false)
            outline.addArc(center: CGPoint(x: 11, y: 4.4), radius: 3.8, startAngle: .degrees(208),
                endAngle: .degrees(332), clockwise: false)
            outline.addArc(center: CGPoint(x: 16, y: 5), radius: 3, startAngle: .degrees(241),
                endAngle: .degrees(450), clockwise: false)
            outline.addLine(to: CGPoint(x: 16, y: 10))
            outline.addRoundedRect(in: CGRect(x: 3, y: 10, width: 16, height: 11),
                cornerSize: CGSize(width: 3, height: 3))
            for x in [1, 21] {
                outline.move(to: CGPoint(x: x, y: 14))
                outline.addLine(to: CGPoint(x: x, y: 17))
            }
            context.stroke(outline, with: .foreground, style: StrokeStyle(lineWidth: 1.4, lineCap: .round))
            var face = Path(roundedRect: CGRect(x: 5, y: 12, width: 12, height: 7), cornerRadius: 2)
            for x in [8, 12] { face.addEllipse(in: CGRect(x: x, y: 14, width: 2, height: 2)) }
            context.fill(face, with: .foreground, style: FillStyle(eoFill: true))
        }.frame(width: 22, height: 22).accessibilityHidden(true)
    }
}

struct PanelButton: ButtonStyle {
    // Select the property wrapper without requiring Xcode's SwiftUI macro plug-in.
    private typealias HoverState = SwiftUI.State<Bool>
    @HoverState private var hover = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .contentShape(Rectangle())
            .background {
                RoundedRectangle(cornerRadius: 10)
                    .fill(Color.primary.opacity(configuration.isPressed ? 0.10 : hover ? 0.05 : 0))
            }
            .onHover { hover = $0 }
    }
}

struct Kitchen: View {
    enum Page { case overview, tickets, roles }

    @Environment(\.colorScheme) var scheme
    let snapshot: Snapshot
    let tip: CGFloat
    let page: Page
    let select: (Page) -> Void

    var secondary: Color { Color(white: scheme == .dark ? 0.68 : 0.42) }

    var header: some View {
        HStack {
            Chef()
            Text("Kitchen").font(.system(size: 20, weight: .bold))
            Spacer()
            if snapshot.error == nil {
                Button {
                    select(page == .roles ? .overview : .roles)
                } label: {
                    HStack(spacing: 7) {
                        Image(systemName: "person.2")
                        Text("\(snapshot.rows.count) 个岗位")
                        Image(systemName: page == .roles ? "chevron.up" : "chevron.down")
                            .font(.system(size: 11, weight: .semibold))
                    }
                    .font(.system(size: 14, weight: .medium))
                    .foregroundStyle(secondary)
                    .padding(7)
                }.help(snapshot.summary)
            }
        }
        .padding(.leading, 22).padding(.trailing, 16)
        .frame(height: 60)
    }

    var waiting: some View {
        Button {
            select(page == .tickets ? .overview : .tickets)
        } label: {
            HStack(spacing: 14) {
                Image(systemName: "envelope.fill")
                    .font(.system(size: 20))
                    .foregroundStyle(.orange)
                    .frame(width: 42, height: 42)
                    .background(.orange.opacity(0.15), in: Circle())
                VStack(alignment: .leading, spacing: 3) {
                    Text((snapshot.unavailable != nil || snapshot.notice != nil ? "至少 " : "") + "\(snapshot.count) 张工单等你回应")
                        .font(.system(size: 19, weight: .semibold))
                    Text(snapshot.breakdown)
                        .font(.system(size: 14, weight: .medium))
                        .foregroundStyle(secondary)
                    if let unavailable = snapshot.unavailable {
                        Text(unavailable).font(.system(size: 12)).foregroundStyle(secondary)
                    }
                }
                Spacer(minLength: 0)
                Image(systemName: page == .tickets ? "chevron.down" : "chevron.right")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(secondary)
            }.padding(.vertical, 9).padding(.horizontal, 8)
        }.padding(.horizontal, 13).padding(.bottom, 12)
    }

    @ViewBuilder
    func issue(_ repo: String, _ number: Int, title: String? = nil, role: String = "",
        @ViewBuilder label: () -> some View) -> some View {
        if let url = issueURL(repo, number) {
            let actor = role.isEmpty ? "" : " · " + role
            let link = "在 GitHub 打开 \(repo) #\(number)" + actor
            let help = [title ?? "", link].filter { !$0.isEmpty }.joined(separator: "\n")
            Button { NSWorkspace.shared.open(url) } label: { label() }
                .help(help)
        } else if let title {
            label().help(title)
        } else {
            label()
        }
    }

    var tickets: some View {
        ForEach(snapshot.projects, id: \.repo) { project in
            ForEach(project.waiting ?? [], id: \.number) { ticket in
                issue(project.repo, ticket.number) {
                    HStack(spacing: 12) {
                        VStack(alignment: .leading, spacing: 4) {
                            Text(ticket.title).font(.system(size: 15, weight: .medium))
                            Text("\(project.name) · #\(String(ticket.number))")
                                .font(.system(size: 13)).foregroundStyle(secondary)
                        }.frame(maxWidth: .infinity, alignment: .leading)
                        Image(systemName: "arrow.up.right").foregroundStyle(secondary)
                    }
                    .multilineTextAlignment(.leading)
                    .padding(10)
                }.padding(.horizontal, 12)
            }
        }
    }

    func activities(at date: Date) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("最近动态").font(.system(size: 14, weight: .semibold))
                Spacer()
                if snapshot.activityPartial && !snapshot.activities.isEmpty {
                    Text("部分动态暂不可用").font(.system(size: 12))
                }
            }.foregroundStyle(secondary).padding(.horizontal, 20).padding(.bottom, 5)
            if snapshot.activities.isEmpty {
                Text(snapshot.activityPartial ? "动态暂不可用" : "暂无动态")
                    .foregroundStyle(secondary).padding(.horizontal, 20).padding(.vertical, 10)
            }
            ForEach(snapshot.activities.indices, id: \.self) { index in
                let event = snapshot.activities[index]
                let label = event.kind.label
                let task = event.task
                issue(event.repo, event.number, title: event.title, role: event.role) {
                    HStack(spacing: 18) {
                        Image(systemName: label.icon)
                            .font(.system(size: 21, weight: .medium))
                            .foregroundStyle(label.color)
                            .frame(width: 34)
                        VStack(alignment: .leading, spacing: 3) {
                            Text(task ?? label.title).font(.system(size: 16, weight: .semibold))
                                .lineLimit(1).truncationMode(.tail)
                            HStack(spacing: 4) {
                                Text(event.project).truncationMode(.middle)
                                Text("· #\(String(event.number))").fixedSize()
                                if task != nil {
                                    Text("· " + event.kind.action).fixedSize()
                                } else if !event.role.isEmpty {
                                    Text("· " + event.role)
                                }
                            }
                            .lineLimit(1).font(.system(size: 13, weight: .medium))
                            .foregroundStyle(secondary)
                        }
                        Spacer(minLength: 0)
                        Text(event.relativeTime(at: date))
                            .font(.system(size: 13, weight: .medium))
                            .foregroundStyle(secondary).fixedSize()
                    }
                    .frame(height: 58).padding(.horizontal, 8)
                }
                .overlay(alignment: .bottomLeading) {
                    if index + 1 < snapshot.activities.count {
                        Rectangle().fill(.primary.opacity(0.15)).frame(width: 1, height: 22)
                            .offset(x: 24.5, y: 11).allowsHitTesting(false)
                    }
                }
                .padding(.horizontal, 12)
            }
        }
    }

    func roles(at date: Date) -> some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(alignment: .firstTextBaseline) {
                Text(snapshot.summary)
                Spacer()
                Text("更新于 " + snapshot.stamp).monospacedDigit().fixedSize()
            }.foregroundStyle(secondary)
            ForEach(snapshot.rows.indices, id: \.self) { index in
                let row = snapshot.rows[index]
                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Text(row.name).font(.system(size: 15, weight: .semibold))
                        Spacer()
                        HStack(spacing: 6) {
                            Circle().frame(width: 7, height: 7)
                            Text(row.state).fontWeight(.medium)
                        }.foregroundColor(row.color).fixedSize()
                    }
                    Text([row.detail, row.heartbeatText(at: date)].filter { !$0.isEmpty }.joined(separator: " · "))
                        .font(.system(size: 12.5).monospacedDigit()).foregroundStyle(secondary)
                }
            }
        }.padding(.horizontal, 22)
    }

    var content: some View {
        VStack(alignment: .leading, spacing: 0) {
            if let notice = snapshot.notice {
                Text(notice).font(.system(size: 13)).foregroundStyle(amberInk)
                    .padding(.horizontal, 22).padding(.bottom, 10)
            }
            if let error = snapshot.error {
                Text(error).foregroundStyle(secondary).padding(.horizontal, 22).padding(.bottom, 8)
            } else if page == .roles {
                TimelineView(.periodic(from: .now, by: 1)) { roles(at: $0.date) }
            } else {
                if snapshot.count > 0 {
                    waiting
                    Divider().padding(.horizontal, 20).padding(.bottom, page == .tickets ? 5 : 14)
                } else if let unavailable = snapshot.unavailable {
                    Text(unavailable).foregroundStyle(secondary)
                        .padding(.horizontal, 20).padding(.bottom, 18)
                }
                if page == .tickets {
                    tickets
                } else {
                    TimelineView(.periodic(from: .now, by: 15)) { activities(at: $0.date) }
                }
            }
        }.frame(maxWidth: .infinity, alignment: .leading).padding(.bottom, 16)
    }

    var body: some View {
        let shape = Bubble(tip: tip)
        VStack(spacing: 0) {
            header
            ViewThatFits(in: .vertical) {
                content.fixedSize(horizontal: false, vertical: true)
                ScrollView { content }.padding(.bottom, 10).id(page)
            }
        }
        .buttonStyle(PanelButton())
        .foregroundStyle(scheme == .dark ? Color.white : Color.black)
        .frame(width: width)
        .padding(.bottom, arrow)
        .background(.thinMaterial, in: shape)
        .overlay(shape.stroke(.primary.opacity(0.16), lineWidth: 1))
    }
}

// Convert Window Server coordinates to AppKit points. Read only Orca geometry.
func orcaBottom(near cursor: NSPoint) -> NSPoint? {
    guard let top = NSScreen.screens.first?.frame.maxY,
        let pid = NSRunningApplication.runningApplications(withBundleIdentifier: "com.stablyai.orca").first?
            .processIdentifier,
        let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID)
            as? [[String: Any]]
    else { return nil }
    var first: NSRect?
    for entry in info
    where entry[kCGWindowOwnerPID as String] as? Int32 == pid && entry[kCGWindowLayer as String] as? Int == 0 {
        guard let b = entry[kCGWindowBounds as String] as? [String: CGFloat],
            let x = b["X"], let y = b["Y"], let w = b["Width"], let h = b["Height"], w >= 350, h >= 250
        else { continue }
        let rect = NSRect(x: x, y: top - y - h, width: w, height: h)
        if first == nil { first = rect }
        if rect.insetBy(dx: 0, dy: -2).contains(cursor), abs(cursor.y - rect.minY - 12) < 17 {
            return NSPoint(x: cursor.x, y: rect.minY + 12)
        }
    }
    guard let rect = first else { return nil }
    return NSPoint(x: rect.maxX - 190, y: rect.minY + 12)
}

final class Peek: NSPanel {
    override var canBecomeKey: Bool { false }
    override var canBecomeMain: Bool { false }
}

@MainActor
final class Controller: NSObject, NSApplicationDelegate {
    let panel = Peek(
        contentRect: .zero, styleMask: [.nonactivatingPanel, .borderless],
        backing: .buffered, defer: false)
    var outside: Any?
    var anchor = NSPoint.zero
    var page: Kitchen.Page = .overview

    func applicationDidFinishLaunching(_ note: Notification) {
        panel.title = "Kitchen"
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(appChanged(_:)),
            name: NSWorkspace.didActivateApplicationNotification, object: nil)
        DispatchQueue.global().async {
            let decoder = JSONDecoder()
            while let line = readLine() {
                if let snapshot = try? decoder.decode(Snapshot.self, from: Data(line.utf8)) {
                    DispatchQueue.main.async { self.present(snapshot) }
                }
            }
            DispatchQueue.main.async { NSApp.terminate(nil) }
        }
    }

    @objc func appChanged(_ event: Notification) {
        let app = event.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication
        if app?.bundleIdentifier != "com.stablyai.orca" { dismiss() }
    }

    func dismiss() {
        if let outside { NSEvent.removeMonitor(outside) }
        outside = nil
        panel.orderOut(nil)
        panel.contentViewController = nil
    }

    func render(_ snapshot: Snapshot, page requested: Kitchen.Page) {
        guard let screen = NSScreen.screens.first(where: { $0.frame.contains(anchor) }) else {
            dismiss()
            return
        }
        let bounds = screen.visibleFrame.contains(anchor) ? screen.visibleFrame : screen.frame
        page = snapshot.error != nil || (requested == .tickets && snapshot.count == 0) ? .overview : requested
        let x = min(max(anchor.x - width / 2, bounds.minX + 8), bounds.maxX - width - 8).rounded()
        let tip = min(max(anchor.x - x, 27), width - 27)
        let content = Kitchen(snapshot: snapshot, tip: tip, page: page) { [weak self] next in
            self?.render(snapshot, page: next)
        }
        let host: NSHostingController<Kitchen>
        if let current = panel.contentViewController as? NSHostingController<Kitchen> {
            host = current
            host.rootView = content
        } else {
            host = NSHostingController(rootView: content)
            host.sizingOptions = []
            panel.contentViewController = host
        }
        let top = bounds.maxY - 6
        let bottom = max(bounds.minY + 5, anchor.y + 16)
        let limit = min(540, bounds.height - 11, max(170, top - bottom))
        let size = host.sizeThatFits(in: NSSize(width: width, height: limit))
        let height = ceil(size.height)
        let y = min(bottom, top - height).rounded()
        panel.setFrame(NSRect(x: x, y: y, width: width, height: height), display: true)
    }

    func present(_ snapshot: Snapshot) {
        guard snapshot.show || panel.isVisible else { return }
        if snapshot.show {
            let cursor = NSEvent.mouseLocation
            anchor = orcaBottom(near: cursor) ?? cursor
        }
        render(snapshot, page: snapshot.show ? .overview : page)
        guard snapshot.show, panel.contentViewController != nil else { return }
        panel.orderFrontRegardless()
        panel.displayIfNeeded()
        if outside == nil {
            outside = NSEvent.addGlobalMonitorForEvents(matching: [
                .leftMouseDown, .rightMouseDown, .otherMouseDown,
            ]) { [weak self] _ in
                self?.dismiss()
            }
        }
        if panel.isVisible {
            print("shown")
            fflush(stdout)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let controller = Controller()
app.delegate = controller
app.run()
