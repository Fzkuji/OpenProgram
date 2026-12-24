; Run one of the PowerShell hooks below and leave its exit code and output on
; the stack. The script's text goes to -Command, never to -File: an execution
; policy, including one a company sets by Group Policy (AllSigned, Restricted),
; only governs script files, and -ExecutionPolicy Bypass cannot override a
; Group Policy. The two paths travel in environment variables, so a user name
; with a quote in it cannot break the command. Every hook takes -InstallRoot.
!macro openProgramHook SCRIPT ARGUMENTS
  InitPluginsDir
  File /oname=$PLUGINSDIR\${SCRIPT} "${BUILD_RESOURCES_DIR}\${SCRIPT}"
  System::Call 'Kernel32::SetEnvironmentVariable(t, t)i ("OPENPROGRAM_HOOK", "$PLUGINSDIR\${SCRIPT}").r0'
  System::Call 'Kernel32::SetEnvironmentVariable(t, t)i ("OPENPROGRAM_INSTALL_ROOT", "$INSTDIR").r0'
  nsExec::ExecToStack `"$SYSDIR\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command "& ([scriptblock]::Create([IO.File]::ReadAllText($$env:OPENPROGRAM_HOOK))) -InstallRoot $$env:OPENPROGRAM_INSTALL_ROOT ${ARGUMENTS}"`
!macroend

; Stop background processes that run from an existing install before
; electron-builder launches its uninstaller. `customInit` runs after
; initMultiUser has restored the existing InstallLocation, so $INSTDIR is
; authoritative for both default and user-selected installation directories.
; A fresh install has nothing to stop and runs no PowerShell at all; the two
; files checked are the ones prepare-upgrade.ps1 takes as proof of an install.
;
; The visible Electron process remains handled by electron-builder's default
; CHECK_APP_RUNNING implementation. This hook only owns processes that run from
; the installation root. A thin install runs its worker from the version store
; in the user's state directory, which an upgrade of the shell does not touch.
!macro customInit
  ${If} ${FileExists} "$INSTDIR\OpenProgram.exe"
  ${AndIf} ${FileExists} "$INSTDIR\resources\app.asar"
    DetailPrint "Stopping OpenProgram background processes..."
    !insertmacro openProgramHook prepare-upgrade.ps1 ""
    Pop $0
    Pop $1
    ${If} $0 != 0
      DetailPrint "Unable to stop OpenProgram background processes: $1"
      MessageBox MB_OK|MB_ICONSTOP "OpenProgram could not stop its background worker. Close OpenProgram and try the installer again." /SD IDOK
      SetErrorLevel 12
      Quit
    ${EndIf}
  ${EndIf}
!macroend

; "Open with OpenProgram" in the user's Explorer menu, for a file, a folder, a
; folder's background and a drive. The App reads the path from --open-path=
; (main/windows/open-path.js). Explorer runs a command once per selected item,
; so the entry is offered for one item only. Windows 11 lists it under "Show
; more options": its short menu takes entries from signed packages alone.
; The App looks at the entries at each start (main/windows/explorer-menu.js):
; it writes them after an update that did not run this installer, puts them in
; its own language, and removes them where the user switched them off.
!macro openProgramMenuEntry KEY PATH
  ${if} $LANGUAGE == 2052
  ${orif} $LANGUAGE == 1028
    ; "Open with OpenProgram" in Chinese. As code points: makensis may read a
    ; file without a byte order mark in the build computer's code page.
    WriteRegStr HKCU "${KEY}" "" "${U+7528} OpenProgram ${U+6253}${U+5F00}"
  ${else}
    WriteRegStr HKCU "${KEY}" "" "Open with OpenProgram"
  ${endif}
  WriteRegStr HKCU "${KEY}" "Icon" "$INSTDIR\OpenProgram.exe"
  WriteRegStr HKCU "${KEY}" "MultiSelectModel" "Single"
  WriteRegStr HKCU "${KEY}\command" "" '"$INSTDIR\OpenProgram.exe" "--open-path=${PATH}"'
!macroend

; Leave in $1 the start of a command of the user's registry, as long as this
; folder's path, without the quote it may begin with.
!macro openProgramCommandFolder KEY VALUE
  ReadRegStr $0 HKCU "${KEY}" "${VALUE}"
  StrCpy $1 $0 1
  StrCmp $1 '"' 0 +2
  StrCpy $0 $0 "" 1
  StrLen $1 "$INSTDIR\"
  StrCpy $1 $0 $1
!macroend

; Take the menu entry away when it starts the App of this folder; another
; install may have replaced it.
!macro openProgramForgetMenuEntry KEY
  !insertmacro openProgramCommandFolder "${KEY}\command" ""
  ${if} $1 == "$INSTDIR\"
    DeleteRegKey HKCU "${KEY}"
  ${endif}
!macroend

; The same for the value that starts the App at sign-in, written by its
; setting (main/windows/window-shell.js), with the state Task Manager keeps.
!macro openProgramForgetSignIn
  !insertmacro openProgramCommandFolder "Software\Microsoft\Windows\CurrentVersion\Run" "OpenProgram"
  ${if} $1 == "$INSTDIR\"
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Run" "OpenProgram"
    DeleteRegValue HKCU "Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run" "OpenProgram"
  ${endif}
!macroend

; List this App among the version store's users (runtime-users.ps1), so the
; last uninstaller knows whether the store is still needed. Only a store that
; already holds a version is touched: a first launch seeds into an empty
; folder, and the worker lists the App itself once it runs. A failure here only
; means the uninstaller later will not offer to delete the store.
!macro customInstall
  !insertmacro openProgramHook runtime-users.ps1 "-Action add"
  Pop $0
  Pop $1
  !insertmacro openProgramMenuEntry "Software\Classes\*\shell\OpenProgram" "%1"
  !insertmacro openProgramMenuEntry "Software\Classes\Directory\shell\OpenProgram" "%V"
  !insertmacro openProgramMenuEntry "Software\Classes\Directory\Background\shell\OpenProgram" "%V"
  !insertmacro openProgramMenuEntry "Software\Classes\Drive\shell\OpenProgram" "%V"
!macroend

; A real uninstall, not the old copy that an upgrade or a reinstall removes
; first (electron-builder passes that one --updated). The worker and its logon
; task run from the version store in the user's state directory, so they would
; outlive the App. Stop them here. What the state directory holds, the version
; store and the user's data, goes only when the user says so. A worker that
; will not stop does not block the uninstall.
; The openprogram:// registration, the Explorer menu entries and the start at
; sign-in go with the App; the App's own data goes only when the user says so.
; Each question is in Chinese where Windows is. electron-builder has makensis read
; the scripts as UTF-8 (-INPUTCHARSET UTF8).
!macro customUnInstall
  ${ifNot} ${isUpdated}
    DetailPrint "Stopping the OpenProgram background worker..."
    !insertmacro openProgramHook remove-background.ps1 ""
    Pop $0
    Pop $1
    ${if} $0 != 0
      DetailPrint "The OpenProgram background worker is still running: $1"
    ${endif}
    ; The last install that used the downloaded runtime versions offers to
    ; delete them. The answer defaults to No, and a silent uninstall keeps
    ; them.
    !insertmacro openProgramHook runtime-users.ps1 "-Action remove"
    Pop $0
    Pop $1
    StrCpy $2 $0
    ${if} $0 == 10
      ${if} $LANGUAGE != 2052
      ${andif} $LANGUAGE != 1028
        MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONQUESTION "No other OpenProgram install uses the downloaded runtime versions (about $1 GB).$\r$\n$\r$\nAlso delete them? Your conversations, settings and credentials are a separate question." /SD IDNO IDNO keep_runtime
      ${else}
        MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONQUESTION "没有其他 OpenProgram 安装在使用已下载的运行时版本（约 $1 GB）。$\r$\n$\r$\n是否一并删除？对话、设置和凭据会另外询问。" /SD IDNO IDNO keep_runtime
      ${endif}
        !insertmacro openProgramHook runtime-users.ps1 "-Action delete"
        Pop $0
        Pop $1
      keep_runtime:
    ${endif}
    ; The user's own data, asked about twice and kept by default and in a silent
    ; uninstall. Another install that uses the same folder keeps it without a
    ; question.
    ${if} ${FileExists} "$PROFILE\.openprogram\*.*"
      ${if} $2 != 10
      ${andif} ${FileExists} "$PROFILE\.openprogram\runtime\current"
        DetailPrint "$PROFILE\.openprogram is kept: another OpenProgram install uses it."
      ${else}
        ${if} $LANGUAGE != 2052
        ${andif} $LANGUAGE != 1028
          MessageBox MB_YESNO|MB_ICONQUESTION "Keep your OpenProgram data in this folder?$\r$\n$\r$\n$PROFILE\.openprogram$\r$\n$\r$\nIt holds your conversations with their files, Memory, settings, credentials, installed programs and backups. OpenProgram finds them again when you install it later.$\r$\n$\r$\nYes keeps it. No deletes it, after one more question." /SD IDYES IDYES keep_data
        ${else}
          MessageBox MB_YESNO|MB_ICONQUESTION "是否保留此文件夹中的 OpenProgram 数据？$\r$\n$\r$\n$PROFILE\.openprogram$\r$\n$\r$\n其中有你的对话及其文件、记忆、设置、凭据、已安装的程序和备份。以后重新安装时，OpenProgram 会继续使用它们。$\r$\n$\r$\n选择“是”会保留。选择“否”会在再次确认后删除。" /SD IDYES IDYES keep_data
        ${endif}
        ${if} $LANGUAGE != 2052
        ${andif} $LANGUAGE != 1028
          MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONEXCLAMATION "Delete everything in $PROFILE\.openprogram now? It cannot be recovered." /SD IDNO IDNO keep_data
        ${else}
          MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONEXCLAMATION "现在删除 $PROFILE\.openprogram 中的所有内容？删除后无法恢复。" /SD IDNO IDNO keep_data
        ${endif}
          DetailPrint "Deleting $PROFILE\.openprogram..."
          !insertmacro openProgramHook runtime-users.ps1 "-Action delete-data"
          Pop $0
          Pop $1
          ${if} $0 == 3
            ${if} $LANGUAGE != 2052
            ${andif} $LANGUAGE != 1028
              MessageBox MB_OK|MB_ICONEXCLAMATION "$PROFILE\.openprogram is kept. These Apps still use OpenProgram's models, and their own settings are saved in that folder: $1$\r$\n$\r$\nTo disconnect them, install OpenProgram again and run: openprogram gateway disconnect-all" /SD IDOK
            ${else}
              MessageBox MB_OK|MB_ICONEXCLAMATION "$PROFILE\.openprogram 已保留。以下 App 仍在使用 OpenProgram 的模型，它们原来的设置保存在该文件夹中：$1$\r$\n$\r$\n如需断开连接，请重新安装 OpenProgram 并运行：openprogram gateway disconnect-all" /SD IDOK
            ${endif}
          ${elseif} $0 != 0
            ${if} $LANGUAGE != 2052
            ${andif} $LANGUAGE != 1028
              MessageBox MB_OK|MB_ICONEXCLAMATION "Some files in $PROFILE\.openprogram are in use and were not deleted. Delete the folder yourself." /SD IDOK
            ${else}
              MessageBox MB_OK|MB_ICONEXCLAMATION "$PROFILE\.openprogram 中有些文件正在使用，未能删除。请自行删除该文件夹。" /SD IDOK
            ${endif}
          ${endif}
        keep_data:
      ${endif}
    ${endif}
    ; The App registers openprogram:// for the user each time it starts, so a
    ; second install, or another program, may own the key by now. It is
    ; deleted only when its command, with or without a quote at the start,
    ; runs a program from this folder. The comparison ignores letter case.
    ReadRegStr $0 HKCU "Software\Classes\openprogram\shell\open\command" ""
    StrCpy $1 $0 1
    StrCmp $1 '"' 0 +2
    StrCpy $0 $0 "" 1
    StrLen $1 "$INSTDIR\"
    StrCpy $1 $0 $1
    ${if} $1 == "$INSTDIR\"
      DeleteRegKey HKCU "Software\Classes\openprogram"
    ${endif}
    !insertmacro openProgramForgetMenuEntry "Software\Classes\*\shell\OpenProgram"
    !insertmacro openProgramForgetMenuEntry "Software\Classes\Directory\shell\OpenProgram"
    !insertmacro openProgramForgetMenuEntry "Software\Classes\Directory\Background\shell\OpenProgram"
    !insertmacro openProgramForgetMenuEntry "Software\Classes\Drive\shell\OpenProgram"
    !insertmacro openProgramForgetSignIn
    ; Electron keeps the App's data in the user's %APPDATA% under the package
    ; name, for an install for all users too, so two installs of one user share
    ; it. The page's IndexedDB and localStorage there hold the only copy of file
    ; drafts, unsent messages, bookmarks and appearance; the question names them.
    ${if} $installMode == "all"
      SetShellVarContext current
    ${endif}
    ${if} ${FileExists} "$APPDATA\openprogram-desktop\*.*"
      ${if} $LANGUAGE != 2052
      ${andif} $LANGUAGE != 1028
        MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONQUESTION "Also delete the data that the OpenProgram App keeps in this folder?$\r$\n$\r$\n$APPDATA\openprogram-desktop$\r$\n$\r$\nIt holds unsaved file edits, unsent messages, bookmarks, appearance and other App preferences, the window layout, browsing history and the sign-ins in browser tabs. They cannot be recovered. Another OpenProgram App installed for you uses the same folder.$\r$\n$\r$\nConversations, provider settings and credentials in $PROFILE\.openprogram are a separate question." /SD IDNO IDNO keep_app_data
      ${else}
        MessageBox MB_YESNO|MB_DEFBUTTON2|MB_ICONQUESTION "是否一并删除 OpenProgram App 保存在此文件夹中的数据？$\r$\n$\r$\n$APPDATA\openprogram-desktop$\r$\n$\r$\n其中有未保存的文件编辑、未发送的消息、书签、外观等 App 偏好设置、窗口布局、浏览历史，以及浏览器标签页中的登录信息。删除后无法恢复。为你安装的另一个 OpenProgram App 也使用这个文件夹。$\r$\n$\r$\n$PROFILE\.openprogram 中的对话、模型服务设置和凭据会另外询问。" /SD IDNO IDNO keep_app_data
      ${endif}
        RMDir /r "$APPDATA\openprogram-desktop"
      keep_app_data:
    ${endif}
    ${if} $installMode == "all"
      SetShellVarContext all
    ${endif}
  ${endif}
!macroend
