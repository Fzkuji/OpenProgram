/**
 * Channel-flow pickers — the 6 picker states the /channel command
 * walks the user through:
 *   channel → channel_account → channel_action
 *     → channel_peer_input → channel_overwrite_confirm
 * plus the read-only channel_qr_wait card the WeChat QR-login flow
 * renders while waiting for a phone scan.
 *
 * Split out of pickerRouter.tsx because these six branches alone
 * dominate the router file (~340 lines of 600). The dispatcher in
 * pickerRouter delegates to buildChannelPicker; this file owns all
 * binding/overwrite/QR wiring in one place.
 */
import React from 'react';
import { Box, Text } from '../../../runtime/index';
import { Picker, PickerItem } from '../../../components/Picker.js';
import { LineInput } from '../../../components/LineInput.js';
import { usePanelWidth } from '../../../utils/useTerminalWidth.js';
import { findExistingAlias, randomLocalId } from '../helpers.js';
import type { PickerCtx } from '../pickerRouter.js';
import type { PickerKind } from '../types.js';
import { tr } from '../../../i18n.js';

type ChannelKind =
  | 'channel' | 'channel_account' | 'channel_action'
  | 'channel_peer_input' | 'channel_overwrite_confirm' | 'channel_qr_wait';

const ChannelQrWaitCard: React.FC<{
  chosenChannel?: string | null;
  qrAscii?: string | null;
  qrStatus?: string | null;
  colors: PickerCtx['colors'];
}> = ({ chosenChannel, qrAscii, qrStatus, colors }) => {
  const width = usePanelWidth();
  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={colors.primary}
      backgroundColor={colors.surface.subtle}
      paddingX={1}
      marginBottom={1}
      width={width}
      flexShrink={0}
    >
      <Text bold color={colors.primary}>{tr('Scan to log in to ', '扫码登录 ')}{chosenChannel}</Text>
      <Text color={colors.channelQr.hint}>{tr('Open WeChat on your phone → tap [+] → "Scan QR"', '打开手机微信 → 点击 [+] → “扫一扫”')}</Text>
      {qrAscii ? <Text>{qrAscii}</Text> : <Text color={colors.channelQr.hint}>{tr('Loading QR…', '正在加载二维码…')}</Text>}
      <Text color={colors.channelQr.status}>{qrStatus ?? ''}</Text>
      <Text color={colors.channelQr.hint}>{tr('(esc to cancel)', '（esc 取消）')}</Text>
    </Box>
  );
};

export function buildChannelPicker(
  ctx: PickerCtx,
  kind: ChannelKind,
): React.ReactElement | null {
  const {
    client, colors, pushSystem,
    pendingAttach,
    chosenChannel, chosenAccount, conversationId,
    channelAccounts,
    qrAscii, qrStatus,
    setPickerKind, setPendingAttach,
    setChosenChannel, setChosenAccount, setConversationId,
    setQrAscii, setQrStatus, setRegisterForm,
    sessionAliasesRef,
  } = ctx;

  if (kind === 'channel') {
    const channels = ['wechat', 'telegram', 'discord', 'slack'];
    const items: PickerItem<string>[] = channels.map((ch) => ({
      label: ch,
      description:
        channelAccounts.filter((a) => a.channel === ch).length > 0
          ? tr(`${channelAccounts.filter((a) => a.channel === ch).length} account(s) configured`, `已配置 ${channelAccounts.filter((a) => a.channel === ch).length} 个账号`)
          : tr('no account yet', '还没有账号'),
      value: ch,
    }));
    return (
      <Picker
        title={tr("Choose a channel", '选择渠道')}
        items={items}
        onSelect={(it) => {
          setChosenChannel(it.value);
          setPickerKind('channel_account');
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (kind === 'channel_account') {
    const filtered = channelAccounts.filter((a) => a.channel === chosenChannel);
    const accountItems: PickerItem<string>[] = filtered.map((a) => {
      // Surface the current catch-all binding (if any) in the row,
      // so the user sees "selecting this will overwrite X" before
      // pressing Enter — the confirm picker is the safety net,
      // this is the front-page warning.
      const bound = findExistingAlias(
        sessionAliasesRef.current,
        chosenChannel ?? '', a.account_id ?? '', '*',
      );
      const status = a.configured ? tr('logged in', '已登录') : tr('not configured', '未配置');
      return {
        label: a.account_id ?? '',
        description: bound ? tr(`${status} · already bound → ${bound}`, `${status} · 已绑定 → ${bound}`) : status,
        value: a.account_id ?? '',
      };
    });
    const isTokenChannel =
      chosenChannel === 'discord' || chosenChannel === 'telegram' || chosenChannel === 'slack';
    const items: PickerItem<string>[] = [
      ...accountItems,
      isTokenChannel
        ? { label: tr('+ Register new', '+ 注册新账号'), description: tr('paste a bot token to add an account', '粘贴 bot token 以添加账号'), value: '__register__' }
        : { label: tr('+ Register new', '+ 注册新账号'), description: tr('scan a WeChat QR code in this TUI', '在此终端中扫描微信二维码'), value: '__register_wechat__' },
    ];
    return (
      <Picker
        title={tr(`Pick a ${chosenChannel} account`, `选择 ${chosenChannel} 账号`)}
        items={items}
        onSelect={(it) => {
          if (it.value === '__register__') {
            setRegisterForm({ channel: chosenChannel });
            setPickerKind('register_account_id');
            return;
          }
          if (it.value === '__register_wechat__') {
            setRegisterForm({ channel: chosenChannel });
            setPickerKind('register_account_id');
            return;
          }
          // Existing account: bind the current TUI conversation as
          // catch-all in one keypress. Mint a fresh conv id if there
          // isn't one yet — server-side attach_session lazy-creates
          // an empty SessionDB row.
          const targetConvId = conversationId ?? `local_${randomLocalId()}`;
          const okMsg =
            tr(`✅ Bound this conversation to ${chosenChannel}:${it.value}. `, `✅ 已将此会话绑定到 ${chosenChannel}:${it.value}。`) +
            tr(`Every inbound message lands here. Tweak via /bindings.`, '所有收到的消息都会进入这里。用 /bindings 调整。');
          // Detect overwrite ahead of time. Server's attach() does
          // return ``replaced`` so we *would* learn post-hoc — but
          // the user has zero chance to say no at that point.
          // Surfacing it pre-attach turns a silent destructive op
          // into an explicit choice.
          const existing = findExistingAlias(
            sessionAliasesRef.current,
            chosenChannel ?? '', it.value, '*',
          );
          if (existing && existing !== targetConvId) {
            if (!conversationId) setConversationId(targetConvId);
            setPendingAttach({
              channel: chosenChannel ?? '',
              account_id: it.value,
              peer_kind: 'direct',
              peer_id: '*',
              session_id: targetConvId,
              existingSessionId: existing,
              successMessage: okMsg,
            });
            setPickerKind('channel_overwrite_confirm');
            return;
          }
          if (!conversationId) setConversationId(targetConvId);
          client.send({
            action: 'attach_session',
            session_id: targetConvId,
            channel: chosenChannel,
            account_id: it.value,
            peer_kind: 'direct',
            peer_id: '*',
          } as never);
          pushSystem(okMsg);
          setPickerKind(null);
          setChosenChannel(undefined);
          setChosenAccount(undefined);
        }}
        onCancel={() => setPickerKind('channel')}
      />
    );
  }

  if (kind === 'channel_action') {
    // Three-way: catch-all to current conversation, specific peer,
    // or just list/delete existing bindings. Catch-all means every
    // inbound message on this channel:account lands in conversationId
    // — useful for "I want all my wechat replies in this TUI session".
    const items: PickerItem<string>[] = [
      {
        label: tr('Bind ALL inbound to this conversation', '将所有收到的消息绑定到此会话'),
        description: conversationId
          ? tr(`Every ${chosenChannel}:${chosenAccount} message → current chat`, `${chosenChannel}:${chosenAccount} 的所有消息 → 当前会话`)
          : tr(`Every ${chosenChannel}:${chosenAccount} message → a fresh chat (auto-created)`, `${chosenChannel}:${chosenAccount} 的所有消息 → 新会话（自动创建）`),
        value: '__catchall__',
      },
      {
        label: tr('Bind a specific peer to this conversation', '将特定对象绑定到此会话'),
        description: tr('You will be prompted for the peer id (wxid_xxx etc.)', '接下来需要输入对象 ID（wxid_xxx 等）'),
        value: '__peer__',
      },
      {
        label: tr('Show existing bindings', '显示现有绑定'),
        description: tr('List + remove rules later', '以后可列出和移除规则'),
        value: '__list__',
      },
    ];
    return (
      <Picker
        title={tr(`Bind ${chosenChannel}:${chosenAccount} how?`, `如何绑定 ${chosenChannel}:${chosenAccount}？`)}
        items={items}
        onSelect={(it) => {
          if (it.value === '__list__') {
            client.send({ action: 'list_session_aliases' } as never);
            client.send({ action: 'list_channel_bindings' } as never);
            setPickerKind(null);
            setChosenChannel(undefined);
            setChosenAccount(undefined);
            return;
          }
          if (it.value === '__catchall__') {
            // Catch-all = attach with peer_id="*". The bindings/route
            // logic falls through to alias.lookup which matches any
            // peer for this (channel, account) when peer_id == "*".
            // Lazy-create the TUI conversation if there isn't one yet
            // — server-side attach_session backs it with an empty
            // SessionDB row.
            const targetConvId = conversationId ?? `local_${randomLocalId()}`;
            const okMsg =
              tr(`✅ Bound ${chosenChannel}:${chosenAccount} (catch-all) → current conversation. `, `✅ 已将 ${chosenChannel}:${chosenAccount}（全部消息）绑定到当前会话。`) +
              tr(`Channel worker will route every inbound message here.`, '渠道 Worker 会将收到的每条消息转到这里。');
            const existing = findExistingAlias(
              sessionAliasesRef.current,
              chosenChannel ?? '', chosenAccount ?? '', '*',
            );
            if (existing && existing !== targetConvId) {
              if (!conversationId) setConversationId(targetConvId);
              setPendingAttach({
                channel: chosenChannel ?? '',
                account_id: chosenAccount ?? '',
                peer_kind: 'direct',
                peer_id: '*',
                session_id: targetConvId,
                existingSessionId: existing,
                successMessage: okMsg,
              });
              setPickerKind('channel_overwrite_confirm');
              return;
            }
            if (!conversationId) setConversationId(targetConvId);
            client.send({
              action: 'attach_session',
              session_id: targetConvId,
              channel: chosenChannel,
              account_id: chosenAccount,
              peer_kind: 'direct',
              peer_id: '*',
            } as never);
            pushSystem(okMsg);
            setPickerKind(null);
            setChosenChannel(undefined);
            setChosenAccount(undefined);
            return;
          }
          if (it.value === '__peer__') {
            setPickerKind('channel_peer_input');
            return;
          }
        }}
        onCancel={() => setPickerKind('channel_account')}
      />
    );
  }

  if (kind === 'channel_peer_input') {
    return (
      <LineInput
        label={tr(`Peer ID for ${chosenChannel}:${chosenAccount}`, `${chosenChannel}:${chosenAccount} 的对象 ID`)}
        hint={tr("e.g. wxid_xxxx for WeChat. The bot's worker log shows them once messages arrive.", '例如微信的 wxid_xxxx。收到消息后，Worker 日志中会显示。')}
        onSubmit={(v) => {
          const peerId = v.trim();
          if (!peerId) {
            pushSystem(tr('peer id required.', '请输入对象 ID。'));
            return;
          }
          const targetConvId = conversationId ?? `local_${randomLocalId()}`;
          const okMsg =
            tr(`✅ Bound ${chosenChannel}:${chosenAccount}:${peerId} → current conversation.`, `✅ 已将 ${chosenChannel}:${chosenAccount}:${peerId} 绑定到当前会话。`);
          const existing = findExistingAlias(
            sessionAliasesRef.current,
            chosenChannel ?? '', chosenAccount ?? '', peerId,
          );
          if (existing && existing !== targetConvId) {
            if (!conversationId) setConversationId(targetConvId);
            setPendingAttach({
              channel: chosenChannel ?? '',
              account_id: chosenAccount ?? '',
              peer_kind: 'direct',
              peer_id: peerId,
              session_id: targetConvId,
              existingSessionId: existing,
              successMessage: okMsg,
            });
            setPickerKind('channel_overwrite_confirm');
            return;
          }
          if (!conversationId) setConversationId(targetConvId);
          client.send({
            action: 'attach_session',
            session_id: targetConvId,
            channel: chosenChannel,
            account_id: chosenAccount,
            peer_kind: 'direct',
            peer_id: peerId,
          } as never);
          pushSystem(okMsg);
          setPickerKind(null);
          setChosenChannel(undefined);
          setChosenAccount(undefined);
        }}
        onCancel={() => setPickerKind('channel_action')}
      />
    );
  }

  if (kind === 'channel_overwrite_confirm') {
    // Two-option confirm: replace the existing alias or back out.
    // Putting the actual session ids in the title makes the
    // destructive op visible — same model Linear uses for
    // "delete issue X" prompts.
    const p = pendingAttach;
    if (!p) return null;
    return (
      <Picker
        title={
          tr(`${p.channel}:${p.account_id}:${p.peer_id} is already bound to `, `${p.channel}:${p.account_id}:${p.peer_id} 已绑定到`) +
          tr(`${p.existingSessionId}. Replace with ${p.session_id}?`, ` ${p.existingSessionId}。替换为 ${p.session_id}？`)
        }
        items={[
          {
            label: tr('Replace existing binding', '替换现有绑定'),
            description: `${p.existingSessionId} → ${p.session_id}`,
            value: '__yes__',
          },
          {
            label: tr('Cancel', '取消'),
            description: tr('Keep the existing binding, do nothing', '保留现有绑定，不做更改'),
            value: '__no__',
          },
        ]}
        onSelect={(it) => {
          if (it.value === '__yes__') {
            client.send({
              action: 'attach_session',
              session_id: p.session_id,
              channel: p.channel,
              account_id: p.account_id,
              peer_kind: p.peer_kind,
              peer_id: p.peer_id,
            } as never);
            pushSystem(p.successMessage);
          } else {
            pushSystem(
              tr(`Cancelled. ${p.channel}:${p.account_id}:${p.peer_id} `, `已取消。${p.channel}:${p.account_id}:${p.peer_id} `) +
              tr(`still bound to ${p.existingSessionId}.`, `仍绑定到 ${p.existingSessionId}。`),
            );
          }
          setPendingAttach(null);
          setPickerKind(null);
          setChosenChannel(undefined);
          setChosenAccount(undefined);
        }}
        onCancel={() => {
          pushSystem(
            tr(`Cancelled. ${p.channel}:${p.account_id}:${p.peer_id} `, `已取消。${p.channel}:${p.account_id}:${p.peer_id} `) +
            tr(`still bound to ${p.existingSessionId}.`, `仍绑定到 ${p.existingSessionId}。`),
          );
          setPendingAttach(null);
          setPickerKind(null);
          setChosenChannel(undefined);
          setChosenAccount(undefined);
        }}
      />
    );
  }

  if (kind === 'channel_qr_wait') {
    // Read-only "picker" — no input, just renders QR + status until
    // the qr_login envelope handler advances us out.
    return (
      <ChannelQrWaitCard
        chosenChannel={chosenChannel}
        qrAscii={qrAscii}
        qrStatus={qrStatus}
        colors={colors}
      />
    );
  }

  return null;
}
