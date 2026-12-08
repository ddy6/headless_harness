import SwiftUI

/// Keep each report name and value together when macOS groups adjacent static text.
struct ReportField: View {
    let name: String
    let value: String

    init(_ name: String, value: String) {
        self.name = name
        self.value = value
    }

    var body: some View {
        LabeledContent(name, value: value)
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(Text(verbatim: "\(name): \(value)"))
            .accessibilityAddTraits(.isStaticText)
    }
}
