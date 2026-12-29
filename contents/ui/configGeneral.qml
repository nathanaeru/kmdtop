import QtQuick
import QtQuick.Controls as QQC2
import QtQuick.Dialogs as QtDialogs
import QtQuick.Layouts

import org.kde.kcmutils as KCM
import org.kde.kirigami as Kirigami
import org.kde.plasma.plasma5support as Plasma5Support

KCM.SimpleKCM {
    id: configPage

    property alias cfg_command: commandField.text
    property int cfg_pollingRateMs: 1000
    property string cfg_profileName: ""
    property alias cfg_useProfileFont: useProfileFontCheck.checked
    property string cfg_customFontFamily: "Monospace"
    property int cfg_customFontSize: 10
    property string cfg_colorMode: "profile"
    property string cfg_monochromeColor: "#fcfcfc"
    property string cfg_monochromeBackgroundColor: "#1e1e1e"
    property alias cfg_useProfileOpacity: useProfileOpacityCheck.checked
    property int cfg_backgroundOpacity: 85
    property alias cfg_imageMaxWidth: imageWidthSpinBox.value

    property bool profilesLoaded: false
    readonly property var availableFonts: Qt.fontFamilies()
    readonly property bool isMonochromeMode: cfg_colorMode === "monochrome"

    ListModel {
        id: profileModel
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

    function colorToHex(c) {
        var r = Math.round(Math.max(0, Math.min(1, c.r)) * 255).toString(16).padStart(2, "0")
        var g = Math.round(Math.max(0, Math.min(1, c.g)) * 255).toString(16).padStart(2, "0")
        var b = Math.round(Math.max(0, Math.min(1, c.b)) * 255).toString(16).padStart(2, "0")
        return "#" + r + g + b
    }

    function isValidHexColor(text) {
        return /^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(String(text || "").trim())
    }

    function normalizeHexInput(text) {
        var t = String(text || "").trim().toLowerCase()
        if (/^#[0-9a-f]{3}$/.test(t)) {
            return "#" + t[1] + t[1] + t[2] + t[2] + t[3] + t[3]
        }
        return t
    }

    function formatPollingHint(ms) {
        if (ms <= 0) {
            return i18n("Live / App-managed (0)")
        }
        if (ms < 1000) {
            return i18n("%1 ms", ms)
        }
        var secs = ms / 1000.0
        var formatted = (ms % 1000 === 0) ? String(secs) : secs.toFixed(2).replace(/0$/, "")
        return i18n("%1 s", formatted)
    }

    function loadProfiles() {
        var cmdLine = "python3 " + shellQuote(helperScriptPath()) + " --list-profiles"
        profileSource.connectSource(cmdLine)
    }

    function syncProfileSelection() {
        var target = (configPage.cfg_profileName || "").toLowerCase()
        var foundIndex = 0
        for (var i = 0; i < profileModel.count; i++) {
            var item = profileModel.get(i)
            if (item.profileId.toLowerCase() === target || item.displayName.toLowerCase() === target) {
                foundIndex = i
                break
            }
        }
        profileCombo.currentIndex = foundIndex
    }

    function syncFontCombo() {
        var idx = fontFamilyCombo.find(configPage.cfg_customFontFamily)
        if (idx >= 0) {
            fontFamilyCombo.currentIndex = idx
        } else {
            fontFamilyCombo.editText = configPage.cfg_customFontFamily
        }
    }

    Plasma5Support.DataSource {
        id: profileSource
        engine: "executable"
        connectedSources: []

        onNewData: function(sourceName, data) {
            disconnectSource(sourceName)
            profileModel.clear()
            profileModel.append({
                profileId: "",
                displayName: i18n("Auto (Konsole Default)"),
                label: i18n("Auto (Konsole Default)")
            })

            var stdout = data["stdout"] || ""
            try {
                var parsed = JSON.parse(stdout)
                var list = parsed.profiles || []
                for (var i = 0; i < list.length; i++) {
                    var p = list[i]
                    var details = []
                    if (p.colorScheme) {
                        details.push(p.colorScheme)
                    }
                    if (p.fontFamily) {
                        details.push(p.fontFamily + " " + p.fontSize + "pt")
                    }
                    var label = p.name + (details.length > 0 ? " (" + details.join(", ") + ")" : "")
                    profileModel.append({
                        profileId: p.id,
                        displayName: p.name,
                        label: label
                    })
                }
            } catch (err) {
                // Keep default Auto entry on parse error
            }

            configPage.profilesLoaded = true
            configPage.syncProfileSelection()
        }
    }

    QtDialogs.FontDialog {
        id: fontDialog
        title: i18n("Choose Widget Font")
        onAccepted: {
            configPage.cfg_customFontFamily = selectedFont.family
            if (selectedFont.pointSize > 0) {
                configPage.cfg_customFontSize = Math.round(selectedFont.pointSize)
            }
            configPage.syncFontCombo()
        }
    }

    QtDialogs.ColorDialog {
        id: monoFgDialog
        title: i18n("Choose Monochrome Text Color")
        onAccepted: {
            configPage.cfg_monochromeColor = configPage.colorToHex(selectedColor)
        }
    }

    QtDialogs.ColorDialog {
        id: monoBgDialog
        title: i18n("Choose Widget Background Color")
        onAccepted: {
            configPage.cfg_monochromeBackgroundColor = configPage.colorToHex(selectedColor)
        }
    }

    onCfg_profileNameChanged: {
        if (profilesLoaded) {
            syncProfileSelection()
        }
    }

    onCfg_customFontFamilyChanged: syncFontCombo()

    Component.onCompleted: {
        loadProfiles()
        syncFontCombo()
    }

    Kirigami.FormLayout {
        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: i18n("Command")
        }

        QQC2.TextField {
            id: commandField
            Kirigami.FormData.label: i18n("Shell command:")
            Layout.fillWidth: true
            placeholderText: "e.g. htop, df -h, sensors, cal, tail -f, fastfetch"
        }

        QQC2.Label {
            text: i18n("Runs any shell command, pipeline, or live TUI app in a PTY with ANSI colors and iTerm2 (OSC 1337) inline image support.")
            font: Kirigami.Theme.smallFont
            opacity: 0.7
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        RowLayout {
            Kirigami.FormData.label: i18n("Polling rate (ms):")
            spacing: Kirigami.Units.smallSpacing

            QQC2.SpinBox {
                id: pollingSpinBox
                from: 0
                to: 3600000
                stepSize: 100
                editable: true
                value: configPage.cfg_pollingRateMs
                onValueModified: configPage.cfg_pollingRateMs = value
            }

            QQC2.Label {
                text: configPage.formatPollingHint(configPage.cfg_pollingRateMs)
                opacity: 0.75
            }
        }

        QQC2.Label {
            text: i18n("Set to 0 for continuous TUI/streaming apps (e.g. htop, btop, top, tail -f) that refresh themselves, or one-shot commands refreshed manually.")
            font: Kirigami.Theme.smallFont
            opacity: 0.7
            wrapMode: Text.WordWrap
            Layout.fillWidth: true
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: i18n("Konsole Profile")
        }

        RowLayout {
            Kirigami.FormData.label: i18n("Profile:")
            Layout.fillWidth: true
            spacing: Kirigami.Units.smallSpacing
            enabled: configPage.cfg_useProfileFont || !configPage.isMonochromeMode

            QQC2.ComboBox {
                id: profileCombo
                Layout.fillWidth: true
                model: profileModel
                textRole: "label"
                enabled: configPage.profilesLoaded
                onActivated: function(index) {
                    if (index >= 0 && index < profileModel.count) {
                        configPage.cfg_profileName = profileModel.get(index).profileId
                    }
                }
            }

            QQC2.ToolButton {
                icon.name: "view-refresh"
                onClicked: configPage.loadProfiles()
                QQC2.ToolTip.visible: hovered
                QQC2.ToolTip.text: i18n("Reload Konsole profiles")
            }
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: i18n("Font")
        }

        QQC2.CheckBox {
            id: useProfileFontCheck
            Kirigami.FormData.label: i18n("Font source:")
            text: i18n("Use font from Konsole profile")
        }

        RowLayout {
            Kirigami.FormData.label: i18n("Typeface:")
            Layout.fillWidth: true
            spacing: Kirigami.Units.smallSpacing
            enabled: !useProfileFontCheck.checked

            QQC2.ComboBox {
                id: fontFamilyCombo
                Layout.fillWidth: true
                editable: true
                model: configPage.availableFonts
                onActivated: function(index) {
                    configPage.cfg_customFontFamily = textAt(index)
                }
                onAccepted: {
                    if (editText.trim().length > 0) {
                        configPage.cfg_customFontFamily = editText.trim()
                    }
                }
                onEditTextChanged: {
                    if (activeFocus && editText.trim().length > 0) {
                        configPage.cfg_customFontFamily = editText.trim()
                    }
                }
            }

            QQC2.Button {
                text: i18n("Choose…")
                icon.name: "preferences-desktop-font"
                onClicked: {
                    fontDialog.selectedFont = Qt.font({
                        family: configPage.cfg_customFontFamily,
                        pointSize: configPage.cfg_customFontSize
                    })
                    fontDialog.open()
                }
            }
        }

        QQC2.SpinBox {
            id: customFontSizeSpinBox
            Kirigami.FormData.label: i18n("Font size (pt):")
            enabled: !useProfileFontCheck.checked
            from: 6
            to: 72
            stepSize: 1
            editable: true
            value: configPage.cfg_customFontSize
            onValueModified: configPage.cfg_customFontSize = value
        }

        Kirigami.Separator {
            Kirigami.FormData.isSection: true
            Kirigami.FormData.label: i18n("Colors & Appearance")
        }

        QQC2.ComboBox {
            id: colorModeCombo
            Kirigami.FormData.label: i18n("Color theme:")
            Layout.fillWidth: true
            model: [
                i18n("Use Konsole profile colors"),
                i18n("Custom monochrome theme")
            ]
            currentIndex: configPage.isMonochromeMode ? 1 : 0
            onActivated: function(index) {
                configPage.cfg_colorMode = (index === 1) ? "monochrome" : "profile"
            }
        }

        RowLayout {
            Kirigami.FormData.label: i18n("Monochrome text color:")
            spacing: Kirigami.Units.smallSpacing
            visible: configPage.isMonochromeMode

            QQC2.Button {
                implicitWidth: Kirigami.Units.gridUnit * 3
                implicitHeight: monoFgField.implicitHeight
                onClicked: {
                    monoFgDialog.selectedColor = configPage.cfg_monochromeColor
                    monoFgDialog.open()
                }
                contentItem: Rectangle {
                    radius: Kirigami.Units.cornerRadius
                    color: configPage.cfg_monochromeColor
                    border.width: 1
                    border.color: Kirigami.Theme.disabledTextColor
                }
                QQC2.ToolTip.visible: hovered
                QQC2.ToolTip.text: i18n("Pick monochrome text color")
            }

            QQC2.TextField {
                id: monoFgField
                text: configPage.cfg_monochromeColor
                font.family: "Monospace"
                implicitWidth: Kirigami.Units.gridUnit * 6
                placeholderText: "#fcfcfc"
                onTextEdited: {
                    if (configPage.isValidHexColor(text)) {
                        configPage.cfg_monochromeColor = configPage.normalizeHexInput(text)
                    }
                }
            }
        }

        RowLayout {
            Kirigami.FormData.label: i18n("Background color:")
            spacing: Kirigami.Units.smallSpacing
            visible: configPage.isMonochromeMode

            QQC2.Button {
                implicitWidth: Kirigami.Units.gridUnit * 3
                implicitHeight: monoBgField.implicitHeight
                onClicked: {
                    monoBgDialog.selectedColor = configPage.cfg_monochromeBackgroundColor
                    monoBgDialog.open()
                }
                contentItem: Rectangle {
                    radius: Kirigami.Units.cornerRadius
                    color: configPage.cfg_monochromeBackgroundColor
                    border.width: 1
                    border.color: Kirigami.Theme.disabledTextColor
                }
                QQC2.ToolTip.visible: hovered
                QQC2.ToolTip.text: i18n("Pick widget background color")
            }

            QQC2.TextField {
                id: monoBgField
                text: configPage.cfg_monochromeBackgroundColor
                font.family: "Monospace"
                implicitWidth: Kirigami.Units.gridUnit * 6
                placeholderText: "#1e1e1e"
                onTextEdited: {
                    if (configPage.isValidHexColor(text)) {
                        configPage.cfg_monochromeBackgroundColor = configPage.normalizeHexInput(text)
                    }
                }
            }
        }

        QQC2.CheckBox {
            id: useProfileOpacityCheck
            Kirigami.FormData.label: i18n("Background opacity:")
            text: i18n("Use Konsole color scheme opacity")
            visible: !configPage.isMonochromeMode
        }

        RowLayout {
            Kirigami.FormData.label: configPage.isMonochromeMode ? i18n("Background opacity:") : ""
            Layout.fillWidth: true
            spacing: Kirigami.Units.smallSpacing
            enabled: configPage.isMonochromeMode || !useProfileOpacityCheck.checked

            QQC2.Slider {
                id: opacitySlider
                Layout.fillWidth: true
                from: 0
                to: 100
                stepSize: 1
                snapMode: QQC2.Slider.SnapAlways
                value: configPage.cfg_backgroundOpacity
                onMoved: configPage.cfg_backgroundOpacity = Math.round(value)
            }

            QQC2.SpinBox {
                id: opacitySpinBox
                from: 0
                to: 100
                stepSize: 5
                editable: true
                value: configPage.cfg_backgroundOpacity
                onValueModified: configPage.cfg_backgroundOpacity = value
                textFromValue: function(val, locale) {
                    return val + "%"
                }
                valueFromText: function(text, locale) {
                    var parsed = parseInt(String(text).replace("%", "").trim(), 10)
                    return isNaN(parsed) ? configPage.cfg_backgroundOpacity : Math.max(0, Math.min(100, parsed))
                }
            }
        }

        QQC2.SpinBox {
            id: imageWidthSpinBox
            Kirigami.FormData.label: i18n("Max inline image width (px):")
            from: 64
            to: 1024
            stepSize: 16
            editable: true
        }
    }
}
