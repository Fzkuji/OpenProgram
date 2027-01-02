"""What the iPhone app may add to Telegram's own screens, read from its source.

The app itself needs Xcode and Telegram's source, so its build is not a test.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys

import pytest

from tests.support.repository import ROOT

IOS = ROOT / "apps/mobile/ios"
#: Telegram's texts, there once its source was copied into this checkout.
TELEGRAM_ENGLISH = IOS / "OpenProgram/Telegram/en.lproj/Localizable.strings"


def test_the_app_adds_no_tab_and_opens_on_the_projects() -> None:
    """Telegram's chat list is the projects. The one change to its tabs is
    that the agents' list takes the place of the contacts."""
    patch = (IOS / "TelegramKit/Patches/Modules/TelegramUI.patch").read_text(encoding="utf-8")
    root = patch.split("+++ b/Sources/TelegramRootController.swift\n", 1)[1].split("\n--- a/", 1)[0]
    tabs = re.compile(r"\bcontrollers\.(?:append|insert)|\bcontrollers =|setControllers")
    changed = [line for line in root.splitlines() if line[:1] in "+-" and tabs.search(line)]
    assert [(line[0], line[1:].strip()) for line in changed] == [
        ("-", "controllers.append(contactsController)"),
        ("+", "controllers.append(agentsChatListController)"),
        ("-", "controllers.append(self.contactsController!)"),
        ("+", "controllers.append(self.agentsChatListController ?? self.contactsController!)"),
    ]


def _patch(module: str) -> str:
    return (IOS / f"TelegramKit/Patches/Modules/{module}.patch").read_text(encoding="utf-8")


def test_telegrams_source_is_not_kept_here() -> None:
    """vendor-telegram-ui.sh makes all of Sources from the commit in UPSTREAM."""
    kept = subprocess.run(["git", "ls-files", "apps/mobile/ios/TelegramKit/Sources"], cwd=ROOT,
                          capture_output=True, text=True, check=True).stdout.splitlines()
    assert kept == []


def test_the_projects_show_no_contacts() -> None:
    """Neither of Telegram's chat list screens reads the contacts it lists
    below a few chats, and neither opens New Message, a list of contacts."""
    for module in ("ChatListUI", "ChatListV2Screen"):
        patch = _patch(module)
        assert re.search(r"^-.*Item\.Contacts\.List\(", patch, re.MULTILINE), module
        assert not re.search(r"^[+ ].*Item\.Contacts\.List\(", patch, re.MULTILINE), module
        assert re.search(r"^-.*makeComposeController", patch, re.MULTILINE), module
        assert not re.search(r"^[+ ].*(composePressed\(\)|makeComposeController)", patch, re.MULTILINE), module


def test_settings_offers_no_notifications() -> None:
    """Nothing sends this phone a notification."""
    assert re.search(r"^-.*openSettings\(\.notificationsAndSounds\)", _patch("PeerInfoScreen"), re.MULTILINE)
    assert re.search(r"^-.*= notificationSearchableItems\(", _patch("SettingsUI"), re.MULTILINE)
    settings = (IOS / "OpenProgram/Screens/ServerSettingsController.swift").read_text(encoding="utf-8")
    assert "UNUserNotificationCenter" not in settings


def test_nothing_in_settings_signs_the_phone_out_or_in() -> None:
    """The phone itself is the account: without it Telegram's screens ask for
    a phone number, and no way leads back."""
    settings = _patch("SettingsUI")
    search = settings.split("+++ b/Sources/Search/SettingsSearchableItems.swift\n", 1)[1].split("\n--- a/", 1)[0]
    for left_out in ("profileSearchableItems", "proxySearchableItems", "premiumSearchableItems", "helpSearchableItems",
                     "callSearchableItems", "myProfileSearchableItems", 'id: "delete-account"', 'id: "saved-messages"'):
        assert re.search(rf"^-.*{re.escape(left_out)}", search, re.MULTILINE), left_out
        assert not re.search(rf"^\+.*{re.escape(left_out)}", search, re.MULTILINE), left_out
    assert '+            return id == "privacy" || id == "privacy/open-links" || id.hasPrefix("privacy/passcode")' in search
    tab = _patch("PeerInfoScreen")
    assert re.search(r"^-.*tabBarItemContextActionType = \.always", tab, re.MULTILINE)
    assert re.search(r"^-.*func tabBarItemContextAction\(", tab, re.MULTILINE)
    # An account that was signed out all the same is made anew at the next start.
    seed = (IOS / "OpenProgram/Backend/TelegramAccountSeed.swift").read_text(encoding="utf-8")
    assert ".loggedOut" in seed and "transaction.removeAuth()" in seed


def test_a_pairing_link_is_asked_about_and_known_in_one_place() -> None:
    """A link tapped in a chat, one the phone's camera opens and one Settings
    scans are told apart from others by the same rule."""
    telegram = _patch("TelegramUI")
    assert "+            OpenProgramPairingLink.open?(context, parsedUrl.absoluteString)" in telegram
    assert "+            self.openUrlWhenReady(url: url, external: true)" in telegram
    assert telegram.count("OpenProgramPairingLink.isOne?") == 1
    assert _patch("QrCodeUI").count("OpenProgramPairingLink.isOne?") == 2
    assert "store.pair(link:" not in (IOS / "OpenProgram/Screens/OpenProgramHooksSetup.swift").read_text(encoding="utf-8")


def _strings(name: str) -> dict[str, str]:
    text = (IOS / f"TelegramKit/{name}").read_text(encoding="utf-8")
    return dict(re.findall(r'^"((?:[^"\\]|\\.)*)" = "((?:[^"\\]|\\.)*)";$', text, re.MULTILINE))


def test_this_apps_words_are_in_both_languages() -> None:
    english, chinese = _strings("Strings.overrides"), _strings("Strings.zh-Hans.overrides")
    # A Chinese plural has one form, and what Telegram misspelled in English is right in its Chinese.
    misspelled = {"Settings.SaveToCameraRollInfo", "Settings.PauseMusicOnRecording"}
    assert {re.sub(r"_(0|1|2|3_10|many)$", "_any", key) for key in english.keys() - misspelled} <= chinese.keys()
    assert "Phone or tablet" in english["AuthSessions.AddDevice.ScanInstallInfo"]
    assert "手机或平板" in chinese["AuthSessions.AddDevice.ScanInstallInfo"]
    # What Telegram's own Chinese lacks and this app shows.
    for group in ("Chat.Dictation.", "SpeechToText.", "PhotoEditor.", "Contacts.QrCode."):
        assert any(key.startswith(group) for key in chinese), group


@pytest.mark.skipif(not TELEGRAM_ENGLISH.exists(), reason="Telegram's source is not copied into this checkout")
@pytest.mark.parametrize("name", ["Strings.overrides", "Strings.zh-Hans.overrides"])
def test_only_strings_telegram_has_are_replaced(name) -> None:
    """The copy of Telegram's source, and with it every build for a phone, stops at any other."""
    telegrams = set(re.findall(r'^"([^"]+)"\s*=', TELEGRAM_ENGLISH.read_text(encoding="utf-8"), re.M))
    assert set(_strings(name)) - telegrams == set()


def test_a_string_telegrams_chinese_lacks_is_added(tmp_path) -> None:
    source, overrides, english, output = (tmp_path / name for name in ("source", "overrides", "english", "output"))
    source.write_text('"A" = "Telegram 甲";\n"B" = "乙";\n', encoding="utf-8")
    english.write_text('"A" = "a";\n"B" = "b";\n"C" = "c";\n', encoding="utf-8")
    overrides.write_text('"B" = "二";\n"C" = "丙";\n', encoding="utf-8")
    script = [sys.executable, str(ROOT / "apps/mobile/scripts/telegram_strings.py"), str(source), str(overrides), str(output)]
    assert "does not have: C" in subprocess.run(script, capture_output=True, text=True).stderr
    subprocess.run([*script, str(english)], check=True)
    assert output.read_text(encoding="utf-8") == '"A" = "OpenProgram 甲";\n"B" = "二";\n"C" = "丙";\n'


def test_only_a_debug_build_logs_and_measures_its_memory() -> None:
    """Telegram takes a TestFlight install for an internal build: it writes
    all it does to files, and wakes twice a second to measure its memory."""
    delegate = _patch("TelegramUI").split("+++ b/Sources/AppDelegate.swift\n", 1)[1].split("\n--- a/", 1)[0]
    assert re.search(r'^-.*lastPathComponent == "sandboxReceipt"', delegate, re.MULTILINE)
    assert re.search(r"shortLog\(.*\n(?:\+ *//.*\n)?\+ *if !self\.logToFile \{\n\+ *return$", _patch("TelegramCore"), re.MULTILINE)
    assert re.search(r"^\+ *#if DEBUG\n .*previousReportedMemoryConsumption = 0$", delegate, re.MULTILINE)


def test_appearance_is_answered() -> None:
    """Telegram asks again and again for what fails: the wallpapers and the
    themes of Settings > Appearance have an answer, though it is empty."""
    source = (IOS / "OpenProgram/Backend/TelegramAbsent.swift").read_text(encoding="utf-8")
    for call in ("account.getWallPapers", "account.getThemes", "account.getChatThemes"):
        assert f'"{call}"' in source


def test_the_tabs_of_the_projects_are_chosen_and_not_edited() -> None:
    """A tab is a computer: its menu, which edits, shares and removes a chat
    folder, is left out, and so is the row's menu that puts a chat into one."""
    for module in ("ChatListUI", "ChatListV2Screen"):
        assert re.search(r"^-.*\.tabContextGesture\(id:", _patch(module), re.MULTILINE), module
    assert "+                        let canEditFolderMembership = false" in _patch("ChatListUI")


def test_a_computers_tab_counts_the_projects_unread_on_it() -> None:
    assert "OpenProgramComputers.isUnread($0.key, in: id)" in _patch("ChatListUI")


def test_a_project_opens_as_telegrams_chat_with_tabs() -> None:
    """The owner chose Telegram's chat with an AI bot for projects and agents:
    a tap opens the chat, Telegram positions its tabs, the first
    one is New. No list of chats comes between, and the tabs are not hidden."""
    for module in ("ChatListUI", "ChatListV2Screen"):
        assert not re.search(r"^\+.*navigateToForumChannel\(", _patch(module), re.MULTILINE), module
    telegram = _patch("TelegramUI")
    assert not re.search(r"^[+-].*viewForumAsMessages = \.single\(", telegram, re.MULTILINE)
    assert len(re.findall(r"^\+\s+kind: .*displayForumAsTabs\) \? \.botForum\(forumManagedByUser: true\)", telegram, re.MULTILINE)) == 2
    assert not re.search(r"^\+.*displayForumAsTabs \{\n[+ ]\s+return nil$", telegram, re.MULTILINE)
    placement = IOS / "TelegramKit/Patches/Modules/ChatPresentationInterfaceState.patch"
    changes = [line for line in placement.read_text(encoding="utf-8").splitlines() if line.startswith("+")]
    assert not any("encode(" in line or ".side" in line or "case topicListPanelLocation =" in line for line in changes)
    assert any("topicListPanelPlace" in line for line in changes)
    assert "topicListPanelPlace" not in telegram


def test_project_and_agent_avatars_keep_telegrams_native_shapes() -> None:
    """Every project row uses the ordinary round crop for both photos and letters."""
    item = _patch("ChatListUI").split("+++ b/Sources/Node/ChatListItem.swift\n", 1)[1].split("\n--- a/", 1)[0]
    row = "\n".join(line[1:].strip() for line in item.splitlines() if not line.startswith("-"))
    # Both list implementations pass their location to ChatListItem. Filters
    # change the visible peers, not the location or the avatar's shape.
    assert ("if case .chatList(.root) = item.chatListLocation, case let .channel(channel) = peer, channel.isForum {\n"
            "avatarClipStyle = .round\n} else if isForumAvatar {\navatarClipStyle = .roundedRect") in row
    calls = re.findall(r"self\.avatarNode\.(setPeer(?:V2)?)\(.*?clipStyle: avatarClipStyle,", row)
    assert calls == ["setPeer", "setPeerV2", "setPeer"]
    patches = IOS / "TelegramKit/Patches/Modules"
    for module in ("AvatarNode", "ProfileScreen", "PeerInfoScreen", "ChatListUI", "ChatListV2Screen"):
        path = patches / f"{module}.patch"
        if path.exists():
            changes = "\n".join(line for line in _patch(module).splitlines() if line.startswith(("+", "-")))
            if module == "ChatListUI":
                assert changes.count("avatarClipStyle") == 1
                changes = changes.replace("+                avatarClipStyle = .round", "")
            assert not re.search(r"avatarClipStyle|avatarCornerRadius|isForumShape|isForum = false|addEllipse|clipStyle =|imageNode.cornerRadius", changes), module
    objects = (IOS / "OpenProgram/Backend/TelegramObjects.swift").read_text(encoding="utf-8")
    assert "flags2: bits(19), id: project.channel" in objects
    assert "id: agent.user, accessHash: 1, firstName: agent.name" in objects
    assert not re.search(r"^\+.*navigateToForumChannelImpl\(", _patch("TelegramUI"), re.MULTILINE)


def test_a_chat_offers_no_list_in_place_of_its_tabs() -> None:
    """The menu has no way to Telegram's other look of a forum, and an agent's
    New keeps the tabs and is begun by its first message."""
    lists, telegram = _patch("ChatListUI"), _patch("TelegramUI")
    # An empty page of a bot has a Start button in Telegram.
    assert re.search(r"^\+.*!botInfo\.flags\.contains\(\.hasForum\)", _patch("ChatTextInputPanelNode"), re.MULTILINE)
    # An empty page has no tabs in Telegram; the New Chat tab of an agent is one among them.
    assert len(re.findall(r"^\+.*isEmpty && .*threadId == nil && !chatPresentationInterfaceState\.hasTopics", telegram, re.MULTILINE)) == 2
    for item in ("Chat_ContextViewAsTopics", "Chat_ContextViewAsMessages"):
        assert re.search(rf"^-.*strings\.{item}\b", lists, re.MULTILINE), item
        assert not re.search(rf"^[+ ].*strings\.{item}\b", lists, re.MULTILINE), item

def test_the_answer_in_a_chat_just_begun_is_no_notice() -> None:
    """Until the page has the chat's number it is the page of a new topic."""
    for page in ("topController", "controller"):
        assert f"|| {page}.chatLocation.threadId == EngineMessage.newTopicThreadId" in _patch("TelegramUI")


def test_a_message_an_agent_has_read_has_two_ticks_in_its_chat() -> None:
    """The chat is a thread, and the receipt names the agent and the message."""
    states = _patch("TelegramCore").split("+++ b/State/Sync/StateReplay+ReadStates.swift\n", 1)[1].split("\n--- a/", 1)[0]
    assert re.search(r"^\+.*applyUpdateReadThread\(messageId\.peerId, threadId, messageId\.id, false, nil\)", states, re.MULTILINE)


def test_device_names_use_the_native_preview_and_voiceover_without_resizing_rows() -> None:
    item = _patch("ChatListUI").split("+++ b/Sources/Node/ChatListItem.swift\n", 1)[1].split("\n--- a/", 1)[0]
    changes = "\n".join(line for line in item.splitlines() if line.startswith("+"))
    assert not re.search(r"computerNode|computerFont|itemHeight|TextNode\(|Font\.|addSubnode", changes)
    assert "textAttributedString = " in changes
    assert "OpenProgramComputers.name(" in changes
    assert "result += " in changes
    assert "peerData.messages.first?.threadId" in changes
    for module in ("ChatListUI", "ChatListV2Screen"):
        assert "OpenProgramComputers.changed" in _patch(module)


def test_the_pull_past_the_end_of_a_chat_is_telegrams() -> None:
    """It offers the next chat, and the room Telegram keeps under a prompt for
    its reply is no pull: the arrow stood over the answer buttons there."""
    telegram = _patch("TelegramUI")
    assert not re.search(r"^[+-].*offerNextChannelToRead", telegram, re.MULTILINE)
    assert "+        return offset.map { $0 - min(self.overscrollRestOffset, -self.listView.pinnedMessageRoom) }" in telegram
    assert "+    var pinnedMessageRoom: CGFloat { return self.coreList.currentBottomEdgePinSlack }" in _patch("ChatHistoryListViewBackend")


def test_a_chats_tabs_and_message_box_look_as_telegrams() -> None:
    """The title of a chat and the rows of the lists name its computer."""
    assert "OpenProgramComputers" not in _patch("ChatTextInputPanelNode")
    panel = _patch("ChatSideTopicsPanel")
    assert "OpenProgramComputers.topicSources(component.peerId)" in panel
    assert panel.count("titleText = component.item.displayTitle ?? threadData.info.title") == 2
    assert not re.search(r"^[+-].*(Font\.|\.frame|avatarIconContent|makeEditForumTopicScreen|threadData.info.title =)", panel, re.MULTILINE)


def test_the_apps_texts_are_in_the_language_of_telegrams() -> None:
    """Settings > Language chooses for all of them: none asks for the phone's
    language itself, nor leaves the choice to the bundle."""
    app = IOS / "OpenProgram"
    files = [*app.glob("*.swift"), *app.glob("Backend/*.swift"), *app.glob("Screens/*.swift"),
             *(IOS / "TelegramKit/Replacements").rglob("*.swift")]
    asks = [path.name for path in files if re.search(r"Locale\.preferredLanguages|String\(localized:", path.read_text(encoding="utf-8"))]
    assert asks == ["AppLanguage.swift"]
    # Which language a person speaks is another question than which they read.
    patches = [path.name for path in (IOS / "TelegramKit/Patches/Modules").glob("*.patch")
               if re.search(r"^\+.*Locale\.preferredLanguages", path.read_text(encoding="utf-8"), re.MULTILINE)]
    assert patches == ["ChatInputDictation.patch"]


def test_devices_screen_offers_device_rename() -> None:
    """Settings > Devices lets the person rename this phone and any paired or linked computer."""
    settings = _patch("SettingsUI")
    assert "OpenProgramDeviceHooks.canRename?" in settings
    assert "OpenProgramDeviceHooks.rename?" in settings
    assert "renamedTitle" in settings
    hooks = (IOS / "TelegramKit/Replacements/SettingsUI/Sources/OpenProgramDeviceHooks.swift").read_text(encoding="utf-8")
    assert "public static var canRename:" in hooks
    assert "public static var rename:" in hooks
    computers = (IOS / "OpenProgram/Backend/TelegramComputers.swift").read_text(encoding="utf-8")
    assert "deviceModel: ThisPhone.name" in computers
    setup = (IOS / "OpenProgram/Screens/OpenProgramHooksSetup.swift").read_text(encoding="utf-8")
    assert "OpenProgramDeviceHooks.canRename =" in setup
    assert "OpenProgramDeviceHooks.rename =" in setup


def test_composer_exposes_turn_settings_button() -> None:
    """The narrow chat composer replaces the sticker/emoji accessory slot with a
    native Settings button that opens TurnSettingsController as a modal sheet."""
    panel = _patch("ChatTextInputPanelNode")
    assert "+++ b/Sources/AccessoryItemIconButton.swift" in panel
    assert "Chat/Context Menu/Settings" in panel
    assert "OpenProgramTurnComposer.isEnabled?" in panel
    assert "OpenProgramTurnComposer.accessibilityLabel?" in panel
    assert "OpenProgramTurnComposer.openSettings?" in panel
    # Keep Telegram's narrow single-line composer bar: never force the 2-row agent toolbar layout.
    assert "AgentComposerToolbarView" not in panel
    assert "resolveIsAgentLayout" not in panel
    assert "resolveIsAgentCollapsed" not in panel
    assert "OpenProgramComputers" not in panel
    composer_hook = IOS / "TelegramKit/Replacements/ChatTextInputPanelNode/Sources/OpenProgramTurnComposer.swift"
    assert composer_hook.is_file()
    hook_source = composer_hook.read_text(encoding="utf-8")
    assert "public static var isEnabled:" in hook_source
    assert "public static var accessibilityLabel:" in hook_source
    assert "public static var openSettings:" in hook_source
    assert not (IOS / "OpenProgram/Screens/TurnComposerMenu.swift").exists()
    setup = (IOS / "OpenProgram/Screens/OpenProgramHooksSetup.swift").read_text(encoding="utf-8")
    assert "OpenProgramTurnComposer.isEnabled =" in setup
    assert "OpenProgramTurnComposer.accessibilityLabel =" in setup
    assert "OpenProgramTurnComposer.openSettings =" in setup
    assert "EngineMessage.newTopicThreadId" in setup
    assert "nav.viewControllers.contains(where: { $0 === existing })" in setup
    turn_settings = (IOS / "OpenProgram/Screens/TurnSettingsController.swift").read_text(encoding="utf-8")
    assert "controller.navigationPresentation = .modal" in turn_settings
    assert "ItemListNavigationButton(content: .icon(.close)" in turn_settings
    assert "navigation.viewControllers.contains(where: { $0 === controller })" in turn_settings
    assert "world.readWorktrees(of: chat, changed:" in turn_settings
    assert "worktree" in turn_settings



@pytest.mark.skipif(not shutil.which("bash") or not shutil.which("rsync"), reason="typecheck.sh needs bash and rsync")
def test_typecheck_reads_every_file_of_a_checkout_whose_path_has_spaces(tmp_path) -> None:
    """swiftc splits a response file at unquoted spaces."""
    mobile = tmp_path / 'my "check" out/apps/mobile'
    module = mobile / "ios/TelegramKit/Replacements/Sample Module"
    kept = tmp_path / "kept"
    built = kept / "build/apps/mobile/ios/TelegramKit/Sources/Sample Module"
    objects = (kept / "products/Build/Intermediates.noindex/OpenProgram.build/Debug-iphonesimulator"
               / "OpenProgram.build/Objects-normal/arm64")
    commands = tmp_path / "bin"
    for folder in (mobile / "scripts", mobile / "ios/OpenProgram/Some Screens", module, built, objects, commands):
        folder.mkdir(parents=True)
    shutil.copy(ROOT / "apps/mobile/scripts/typecheck.sh", mobile / "scripts")
    for source in (mobile / "ios/OpenProgram/App.swift", mobile / "ios/OpenProgram/Some Screens/List.swift",
                   module / "Added.swift", built / "Built.swift"):
        source.write_text("")
    (objects / "arguments-1.resp").write_text("-I/kept/TelegramKit/Headers")
    # Splits its response files as swiftc does, and fails on a file that is not there.
    (tmp_path / "swiftc.py").write_text(f"""
import pathlib, shlex, sys
words = [word for argument in sys.argv[1:] for word in
         (shlex.split(pathlib.Path(argument[1:]).read_text()) if argument.startswith("@") else [argument])]
for word in words:
    if word.startswith("/") and word.endswith(".swift"):
        open(word).close()
        print(pathlib.Path(word).name, file=open({str(tmp_path / "read")!r}, "a"))
    elif word.endswith(".swift"):
        sys.exit(f"error: no such file {{word}}")
""")
    (commands / "swiftc").write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(tmp_path / 'swiftc.py'))} \"$@\"\n")
    (commands / "xcrun").write_text("#!/bin/sh\necho /sdk\n")
    for command in commands.iterdir():
        command.chmod(0o755)

    done = subprocess.run(["bash", str(mobile / "scripts/typecheck.sh")], capture_output=True, text=True,
                          env={**os.environ, "PATH": f"{commands}{os.pathsep}{os.environ['PATH']}",
                               "OPENPROGRAM_IOS_BUILD": str(kept)})

    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("2 files of the app compile")
    assert sorted((tmp_path / "read").read_text().split()) == ["Added.swift", "App.swift", "Built.swift", "List.swift"]
