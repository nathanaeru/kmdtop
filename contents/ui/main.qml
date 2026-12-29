import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Layouts

import org.kde.kirigami as Kirigami
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.plasma5support as Plasma5Support
import org.kde.plasma.plasmoid

PlasmoidItem {
    id: root

    preferredRepresentation: fullRepresentation
    // Use NoBackground only so Plasma never draws an opaque theme frame behind our translucent backdrop.
    Plasmoid.backgroundHints: PlasmaCore.Types.NoBackground

    // Configuration bindings
    readonly property string configuredCommand: Plasmoid.configuration.command || "fastfetch"
    readonly property int configuredPollingRateMs: Plasmoid.configuration.pollingRateMs !== undefined
        ? Plasmoid.configuration.pollingRateMs
        : 1000
    readonly property string configuredProfileName: Plasmoid.configuration.profileName || ""
    readonly property bool useProfileFont: Plasmoid.configuration.useProfileFont !== undefined
        ? Plasmoid.configuration.useProfileFont
        : true
    readonly property string customFontFamily: Plasmoid.configuration.customFontFamily || "Monospace"
    readonly property int customFontSize: Plasmoid.configuration.customFontSize || 10
    readonly property string configuredColorMode: Plasmoid.configuration.colorMode || "profile"
    readonly property string monochromeColor: Plasmoid.configuration.monochromeColor || "#fcfcfc"
    readonly property string monochromeBackgroundColor: Plasmoid.configuration.monochromeBackgroundColor || "#1e1e1e"
    readonly property bool useProfileOpacity: Plasmoid.configuration.useProfileOpacity !== undefined
        ? Plasmoid.configuration.useProfileOpacity
        : false
    readonly property int customBackgroundOpacity: Plasmoid.configuration.backgroundOpacity !== undefined
        ? Plasmoid.configuration.backgroundOpacity
        : 85
    readonly property int configuredImageMaxWidth: Plasmoid.configuration.imageMaxWidth || 220

    // When pollingRateMs == 0, run in live streaming mode so continuous TUI apps
    // (htop, btop, top, tail -f, watch, etc.) refresh themselves continuously,
    // while one-shot commands render once and stop cleanly on exit.
    readonly property bool useStreamMode: configuredPollingRateMs === 0

    // Profile values loaded from kmdtop_helper.py
    property string profileFontFamily: "Monospace"
    property int profileFontSize: 10
    property color profileForegroundColor: "#fcfcfc"
    property color profileBackgroundColor: "#232629"
    property real profileOpacity: 1.0
    property string activeProfileName: ""

    // Output state
    property string imageDataUri: ""
    property string richBodyHtml: ""
    property string plainTextOutput: ""
    property string statusError: ""
    property bool isRunning: false
    property string activeSource: ""
    property bool copiedFeedback: false

    // Persistent live-streaming daemon state
    property int streamPort: 0
    property string streamToken: ""
    property int streamSeq: 0
    property bool streamActive: false
    property bool streamExited: false
    property int streamGeneration: 0
    property int pendingSourceGen: 0
    property bool pendingSourceIsStream: false
    property var activePollXhr: null

    // Effective visual properties
    readonly property bool isMonochrome: configuredColorMode === "monochrome"
    readonly property string effectiveFontFamily: useProfileFont ? profileFontFamily : customFontFamily
    readonly property int effectiveFontSize: Math.max(6, useProfileFont ? profileFontSize : customFontSize)
    readonly property color effectiveForegroundColor: isMonochrome ? monochromeColor : profileForegroundColor
    readonly property color effectiveBackgroundColor: isMonochrome ? monochromeBackgroundColor : profileBackgroundColor
    readonly property real effectiveOpacity: (!isMonochrome && useProfileOpacity)
        ? Math.max(0.0, Math.min(1.0, profileOpacity))
        : Math.max(0.0, Math.min(1.0, customBackgroundOpacity / 100.0))

    function colorToHex(c) {
        var r = Math.round(Math.max(0, Math.min(1, c.r)) * 255).toString(16).padStart(2, "0")
        var g = Math.round(Math.max(0, Math.min(1, c.g)) * 255).toString(16).padStart(2, "0")
        var b = Math.round(Math.max(0, Math.min(1, c.b)) * 255).toString(16).padStart(2, "0")
        return "#" + r + g + b
    }

    function escapeCssFamily(family) {
        return String(family || "Monospace").replace(/['"\\;<>]/g, "")
    }

    function escapeHtml(str) {
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
    }

    // Wrap inner HTML in a <div> with explicit CSS font-family, font-size, and color
    // (Qt's <pre> parser overrides font-family with the system default monospace font).
    readonly property string renderedHtml: {
        var body = root.richBodyHtml
        if (body.length === 0 && root.statusError.length > 0) {
            body = root.escapeHtml(root.statusError)
        }
        var css = "margin:0; white-space:pre;"
            + " font-family:'" + root.escapeCssFamily(root.effectiveFontFamily) + "';"
            + " font-size:" + root.effectiveFontSize + "pt;"
            + " color:" + root.colorToHex(root.effectiveForegroundColor) + ";"
        return "<div style=\"" + css + "\">" + body + "</div>"
    }

    FontMetrics {
        id: termFontMetrics
        font.family: root.effectiveFontFamily
        font.pointSize: root.effectiveFontSize
    }

    function helperScriptPath() {
        var resolved = Qt.resolvedUrl("../scripts/kmdtop_helper.py").toString()
        if (resolved.startsWith("file://")) {
            return decodeURIComponent(resolved.slice(7))
        }
        return decodeURIComponent(resolved)
    }

    function shellQuote(str) {
        return "'" + String(str).replace(/'/g, "'\\''") + "'"
    }

    function toBase64Utf8(str) {
        var utf8 = unescape(encodeURIComponent(str))
        return Qt.btoa(utf8)
    }

    function estimateTerminalCols() {
        var charW = Math.max(5, termFontMetrics.averageCharacterWidth || 8)
        var availW = root.width > 0 ? (root.width - Kirigami.Units.largeSpacing * 2) : 0
        if (availW <= 100) {
            return 100
        }
        return Math.max(40, Math.min(240, Math.floor(availW / charW)))
    }

    function estimateTerminalRows() {
        var lineH = Math.max(10, termFontMetrics.height || 18)
        var availH = root.height > 0 ? (root.height - Kirigami.Units.largeSpacing * 2) : 0
        if (availH <= 60) {
            return 30
        }
        return Math.max(8, Math.min(120, Math.floor(availH / lineH)))
    }

    function buildPayloadB64() {
        var payload = JSON.stringify({
            cmd: root.configuredCommand,
            profile: root.configuredProfileName,
            colorMode: root.configuredColorMode,
            monoFg: root.monochromeColor,
            monoBg: root.monochromeBackgroundColor,
            cols: estimateTerminalCols(),
            rows: estimateTerminalRows()
        })
        return toBase64Utf8(payload)
    }

    function applyFrameData(parsed) {
        if (parsed.profile) {
            if (parsed.profile.fontFamily) {
                root.profileFontFamily = parsed.profile.fontFamily
            }
            if (parsed.profile.fontSize && parsed.profile.fontSize > 0) {
                root.profileFontSize = parsed.profile.fontSize
            }
            if (parsed.profile.foreground && !root.isMonochrome) {
                root.profileForegroundColor = parsed.profile.foreground
            }
            if (parsed.profile.background && !root.isMonochrome) {
                root.profileBackgroundColor = parsed.profile.background
            }
            if (parsed.profile.opacity !== undefined) {
                root.profileOpacity = parsed.profile.opacity
            }
            root.activeProfileName = parsed.profile.name || ""
        }

        root.imageDataUri = parsed.imageDataUri || ""
        root.richBodyHtml = parsed.richBodyHtml !== undefined
            ? parsed.richBodyHtml
            : (parsed.richHtml || "")
        root.plainTextOutput = parsed.plainText || ""
        root.statusError = parsed.error || ""
    }

    function copyOutputToClipboard() {
        var textToCopy = root.plainTextOutput.length > 0 ? root.plainTextOutput : root.statusError
        if (textToCopy.length === 0) {
            return
        }
        clipboardHelper.text = textToCopy
        clipboardHelper.selectAll()
        clipboardHelper.copy()
        root.copiedFeedback = true
        copiedFeedbackTimer.restart()
    }

    TextEdit {
        id: clipboardHelper
        visible: false
    }

    Timer {
        id: copiedFeedbackTimer
        interval: 1500
        repeat: false
        onTriggered: root.copiedFeedback = false
    }

    function sendDaemonStop(port, token) {
        if (port <= 0 || !token) {
            return
        }
        var xhr = new XMLHttpRequest()
        xhr.open("GET", "http://127.0.0.1:" + port + "/stop?token=" + encodeURIComponent(token))
        xhr.send()
    }

    function stopStream() {
        root.streamGeneration += 1
        nextPollTimer.stop()
        if (root.activePollXhr !== null) {
            try {
                root.activePollXhr.abort()
            } catch (err) {
                // Ignore abort error
            }
            root.activePollXhr = null
        }
        if (root.streamPort > 0 && root.streamToken.length > 0) {
            sendDaemonStop(root.streamPort, root.streamToken)
        }
        root.streamPort = 0
        root.streamToken = ""
        root.streamSeq = 0
        root.streamActive = false
        root.streamExited = false
    }

    function sendStreamResize() {
        if (!root.streamActive || root.streamExited || root.streamPort <= 0 || root.streamToken.length === 0) {
            return
        }
        var cols = estimateTerminalCols()
        var rows = estimateTerminalRows()
        var xhr = new XMLHttpRequest()
        xhr.open(
            "GET",
            "http://127.0.0.1:" + root.streamPort
                + "/resize?cols=" + cols
                + "&rows=" + rows
                + "&token=" + encodeURIComponent(root.streamToken)
        )
        xhr.send()
    }

    function pollNextFrame(gen) {
        if (gen !== root.streamGeneration || !root.streamActive || root.streamPort <= 0) {
            return
        }

        var xhr = new XMLHttpRequest()
        root.activePollXhr = xhr
        var url = "http://127.0.0.1:" + root.streamPort
            + "/frame?after=" + root.streamSeq
            + "&timeout=4&token=" + encodeURIComponent(root.streamToken)

        xhr.onreadystatechange = function() {
            if (xhr.readyState !== XMLHttpRequest.DONE) {
                return
            }
            if (root.activePollXhr === xhr) {
                root.activePollXhr = null
            }
            if (gen !== root.streamGeneration || !root.streamActive) {
                return
            }

            if (xhr.status === 200) {
                try {
                    var parsed = JSON.parse(xhr.responseText)
                    if (parsed.changed) {
                        root.streamSeq = parsed.seq || (root.streamSeq + 1)
                        root.applyFrameData(parsed)
                    }
                    if (parsed.exited) {
                        root.streamExited = true
                        root.streamActive = false
                        root.streamPort = 0
                        root.streamToken = ""
                        return
                    }
                    nextPollTimer.targetGen = gen
                    nextPollTimer.restart()
                } catch (err) {
                    root.statusError = i18n("Failed to parse stream frame: %1", String(err))
                    root.stopStream()
                }
            } else if (xhr.status !== 0) {
                // Daemon exited or rejected request
                root.streamActive = false
                root.streamPort = 0
                root.streamToken = ""
            }
        }

        xhr.open("GET", url)
        xhr.send()
    }

    Timer {
        id: nextPollTimer
        property int targetGen: 0
        interval: 20
        repeat: false
        onTriggered: root.pollNextFrame(targetGen)
    }

    function startStream() {
        root.stopStream()
        if (root.activeSource !== "") {
            executable.disconnectSource(root.activeSource)
            root.activeSource = ""
        }

        var gen = root.streamGeneration
        var b64 = buildPayloadB64()
        var cmdLine = "python3 " + shellQuote(helperScriptPath()) + " --start-stream --payload-b64 " + b64

        root.isRunning = true
        root.pendingSourceGen = gen
        root.pendingSourceIsStream = true
        root.activeSource = cmdLine
        executable.connectSource(cmdLine)
    }

    function triggerRun(force) {
        if (root.useStreamMode) {
            root.startStream()
            return
        }

        if (root.streamActive || root.streamPort > 0) {
            root.stopStream()
        }

        if (root.isRunning && !force) {
            return
        }
        if (root.activeSource !== "") {
            executable.disconnectSource(root.activeSource)
            root.activeSource = ""
        }

        var b64 = buildPayloadB64()
        var cmdLine = "python3 " + shellQuote(helperScriptPath()) + " --run --payload-b64 " + b64

        root.isRunning = true
        root.pendingSourceGen = root.streamGeneration
        root.pendingSourceIsStream = false
        root.activeSource = cmdLine
        executable.connectSource(cmdLine)
    }

    Plasma5Support.DataSource {
        id: executable
        engine: "executable"
        connectedSources: []

        onNewData: function(sourceName, data) {
            disconnectSource(sourceName)
            var isCurrent = (sourceName === root.activeSource)
            var wasStreamStart = root.pendingSourceIsStream
            var launchGen = root.pendingSourceGen

            if (isCurrent) {
                root.activeSource = ""
                root.isRunning = false
            }

            var stdout = data["stdout"] || ""
            var stderr = data["stderr"] || ""

            if (stdout.trim().length === 0) {
                if (isCurrent) {
                    root.statusError = stderr.trim() || i18n("Command helper returned no output.")
                }
                return
            }

            try {
                var parsed = JSON.parse(stdout)

                if (wasStreamStart) {
                    if (parsed.error) {
                        if (launchGen === root.streamGeneration) {
                            root.statusError = parsed.error
                        }
                        return
                    }
                    if (launchGen !== root.streamGeneration || !root.useStreamMode) {
                        // A newer session or mode switch happened while daemon was starting
                        if (parsed.port && parsed.token) {
                            root.sendDaemonStop(parsed.port, parsed.token)
                        }
                        return
                    }
                    root.streamPort = parsed.port || 0
                    root.streamToken = parsed.token || ""
                    root.streamSeq = 0
                    root.streamExited = false
                    root.streamActive = root.streamPort > 0
                    if (root.streamActive) {
                        root.pollNextFrame(launchGen)
                    }
                    return
                }

                if (!isCurrent) {
                    return
                }
                root.applyFrameData(parsed)
            } catch (err) {
                if (isCurrent) {
                    root.statusError = i18n("Failed to parse helper output: %1", String(err))
                }
            }
        }
    }

    Timer {
        id: refreshTimer
        interval: Math.max(100, root.configuredPollingRateMs)
        running: !root.useStreamMode && root.configuredPollingRateMs > 0
        repeat: true
        onTriggered: root.triggerRun(false)
    }

    // Re-run or restart live stream whenever command, polling mode, or theme settings change
    Timer {
        id: configDebounce
        interval: 150
        repeat: false
        onTriggered: root.triggerRun(true)
    }

    // Debounced SIGWINCH resize notifications for live TUI apps (htop, btop, top, etc.)
    Timer {
        id: resizeDebounce
        interval: 200
        repeat: false
        onTriggered: root.sendStreamResize()
    }

    onConfiguredCommandChanged: configDebounce.restart()
    onConfiguredPollingRateMsChanged: configDebounce.restart()
    onConfiguredProfileNameChanged: configDebounce.restart()
    onConfiguredColorModeChanged: configDebounce.restart()
    onMonochromeColorChanged: if (isMonochrome) configDebounce.restart()
    onMonochromeBackgroundColorChanged: if (isMonochrome) configDebounce.restart()

    onWidthChanged: if (streamActive && !streamExited) resizeDebounce.restart()
    onHeightChanged: if (streamActive && !streamExited) resizeDebounce.restart()
    onEffectiveFontSizeChanged: if (streamActive && !streamExited) resizeDebounce.restart()

    Component.onCompleted: {
        root.triggerRun(true)
    }

    Component.onDestruction: {
        root.stopStream()
    }

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: i18n("Refresh Output")
            icon.name: "view-refresh"
            onTriggered: root.triggerRun(true)
        },
        PlasmaCore.Action {
            text: i18n("Copy Output")
            icon.name: "edit-copy"
            onTriggered: root.copyOutputToClipboard()
        }
    ]

    compactRepresentation: Kirigami.Icon {
        source: "utilities-terminal"
        MouseArea {
            anchors.fill: parent
            onClicked: root.expanded = !root.expanded
        }
    }

    fullRepresentation: Item {
        id: fullRoot

        implicitWidth: Kirigami.Units.gridUnit * 44
        implicitHeight: Kirigami.Units.gridUnit * 22
        Layout.minimumWidth: Kirigami.Units.gridUnit * 16
        Layout.minimumHeight: Kirigami.Units.gridUnit * 8

        HoverHandler {
            id: hoverHandler
        }

        // Styled translucent backdrop controlled by background color + opacity
        Rectangle {
            id: backdrop
            anchors.fill: parent
            radius: Kirigami.Units.cornerRadius * 2
            color: Qt.alpha(root.effectiveBackgroundColor, root.effectiveOpacity)
            border.width: root.effectiveOpacity > 0.05 ? 1 : 0
            border.color: Qt.alpha(root.effectiveForegroundColor, 0.15 * root.effectiveOpacity)
        }

        RowLayout {
            id: contentRow
            anchors.fill: parent
            anchors.margins: Kirigami.Units.largeSpacing
            spacing: Kirigami.Units.largeSpacing

            // Optional iTerm2 inline image panel (OSC 1337)
            Item {
                id: imageContainer
                visible: root.imageDataUri.length > 0
                Layout.fillHeight: true
                Layout.preferredWidth: visible
                    ? Math.min(root.configuredImageMaxWidth, Math.max(80, Math.floor(fullRoot.width * 0.35)))
                    : 0
                Layout.maximumWidth: root.configuredImageMaxWidth
                Layout.alignment: Qt.AlignVCenter

                Image {
                    id: inlineImage
                    anchors.fill: parent
                    source: root.imageDataUri
                    fillMode: Image.PreserveAspectFit
                    asynchronous: true
                    smooth: true
                    mipmap: true
                    cache: false
                }
            }

            // Styled terminal output view (transparent background so backdrop opacity shows through)
            QQC2.ScrollView {
                id: outputScroll
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                background: null

                contentWidth: Math.max(availableWidth, outputText.implicitWidth)
                contentHeight: Math.max(availableHeight, outputText.implicitHeight)

                TextEdit {
                    id: outputText
                    width: Math.max(outputScroll.availableWidth, implicitWidth)
                    height: Math.max(outputScroll.availableHeight, implicitHeight)
                    readOnly: true
                    selectByMouse: true
                    textFormat: TextEdit.RichText
                    wrapMode: TextEdit.NoWrap
                    font.family: root.effectiveFontFamily
                    font.pointSize: root.effectiveFontSize
                    color: root.effectiveForegroundColor
                    selectionColor: root.effectiveForegroundColor
                    selectedTextColor: root.effectiveBackgroundColor
                    text: root.renderedHtml
                }
            }
        }

        // Subtle on-hover action buttons in top-right corner
        Row {
            id: cornerActions
            anchors.top: parent.top
            anchors.right: parent.right
            anchors.margins: Kirigami.Units.smallSpacing
            spacing: Kirigami.Units.smallSpacing
            opacity: (hoverHandler.hovered || cornerHoverHandler.hovered || root.copiedFeedback) ? 0.85 : 0.0
            visible: opacity > 0

            HoverHandler {
                id: cornerHoverHandler
            }

            Behavior on opacity {
                NumberAnimation { duration: Kirigami.Units.shortDuration }
            }

            QQC2.ToolButton {
                id: copyButton
                icon.name: root.copiedFeedback ? "checkmark" : "edit-copy"
                enabled: root.plainTextOutput.length > 0 || root.statusError.length > 0
                onClicked: root.copyOutputToClipboard()

                QQC2.ToolTip.visible: hovered || root.copiedFeedback
                QQC2.ToolTip.text: root.copiedFeedback ? i18n("Copied!") : i18n("Copy terminal output")
            }

            QQC2.ToolButton {
                id: refreshButton
                icon.name: "view-refresh"
                onClicked: root.triggerRun(true)

                QQC2.ToolTip.visible: hovered
                QQC2.ToolTip.text: i18n("Refresh command output")
            }
        }
    }
}
