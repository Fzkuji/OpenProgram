/** A provider's credentials in the TUI: the same ordered list of keys and
 *  signed-in accounts as Settings → LLM Providers → Credentials, through the
 *  shared /credentials and /login endpoints. */
import React from 'react';
import { Picker, PickerItem } from '../../../components/Picker.js';
import { LineInput } from '../../../components/LineInput.js';
import { addMethods, isKey, makeCredentialsClient, statusWord } from '../../../utils/providerAccounts.js';
import { ProviderLoginFlow } from './providerLoginFlow.js';
import type { PickerCtx } from '../pickerRouter.js';
import { tr } from '../../../i18n.js';

export type AccountKind =
  | 'acct_list'
  | 'acct_action'
  | 'acct_rename'
  | 'acct_add_code'
  | 'acct_login_name'
  | 'acct_login_method'
  | 'acct_login';

const ADD = '__add__';
const STRATEGY = '__strategy__';

const STRATEGY_LABEL: Record<string, string> = {
  get in_order() { return tr('in order', '按顺序'); },
  get evenly() { return tr('evenly', '平均分配'); },
  get least_used() { return tr('least used first', '优先使用最少的'); },
};

export function buildProviderAccountsPicker(
  ctx: PickerCtx,
  kind: AccountKind,
): React.ReactElement | null {
  const {
    pushSystem,
    accountsProviderId: provider,
    accountsState: state, setAccountsState,
    accountSelected, setAccountSelected,
    accountLogin, setAccountLogin,
    setPickerKind,
  } = ctx;

  const client = makeCredentialsClient(provider);
  const rows = state.credentials;
  const methods = addMethods(state);
  const signIns = rows.length > 0 && rows.every((row) => !isKey(row));
  const noun = signIns ? tr('account', '账号') : tr('key', '密钥');

  const refresh = async () => {
    try {
      setAccountsState(await client.fetch());
    } catch {
      /* leave the last-known list in place on a transient failure */
    }
  };

  const methodLabel = (id: string): string =>
    methods.find((m) => m.id === id)?.label ?? tr(`Sign in (${id})`, `登录（${id}）`);

  if (kind === 'acct_list') {
    const items: PickerItem<string>[] = rows.map((row) => {
      const tail = row.env_var ? `$${row.env_var}` : row.key_tail ? `····${row.key_tail}` : row.identity.plan ?? '';
      return {
        label: `${row.id === state.active ? '→ ' : '  '}${row.display_label}${tail ? `   ${tail}` : ''}`,
        description: row.id === state.active ? tr(`in use · ${statusWord(row)}`, `使用中 · ${statusWord(row)}`) : statusWord(row),
        value: `acct:${row.id}`,
      };
    });
    if (rows.length > 1 && !signIns && state.strategies.length) {
      items.push({
        label: `⟳ ${tr('Order:', '顺序：')} ${STRATEGY_LABEL[state.strategy] ?? state.strategy}`,
        description: tr('choose how requests spread across the keys', '选择请求在各密钥间的分配方式'),
        value: STRATEGY,
      });
    }
    items.push({
      label: signIns ? tr('＋ Sign in with another account', '＋ 使用其他账号登录') : tr(`＋ Add ${noun}`, `＋ 添加${noun}`),
      description: methods.length > 1 ? tr('paste a key or sign in', '粘贴密钥或登录') : methods[0]?.label,
      value: ADD,
    });

    const title = rows.length
      ? tr(`${provider} credentials — used ${STRATEGY_LABEL[state.strategy] ?? tr('in order', '按顺序')}`, `${provider} 凭据 — 使用方式：${STRATEGY_LABEL[state.strategy] ?? tr('in order', '按顺序')}`)
      : tr(`${provider} credentials — none yet`, `${provider} 凭据 — 尚无`);

    return (
      <Picker
        title={title}
        items={items}
        onSelect={(it) => {
          if (it.value === ADD) {
            setAccountLogin({ name: '', method: methods[0]?.id ?? 'api_key' });
            setPickerKind('acct_login_name');
            return;
          }
          if (it.value === STRATEGY) {
            const all = state.strategies;
            const next = all[(all.indexOf(state.strategy) + 1) % all.length];
            void (async () => {
              await client.setStrategy(next);
              await refresh();
              pushSystem(tr(`${provider} credentials are now used ${STRATEGY_LABEL[next] ?? next}.`, `${provider} 凭据现在的使用方式：${STRATEGY_LABEL[next] ?? next}。`));
            })();
            return;
          }
          setAccountSelected(it.value.slice('acct:'.length));
          setPickerKind('acct_action');
        }}
        onCancel={() => setPickerKind(null)}
      />
    );
  }

  if (kind === 'acct_action') {
    const sel = accountSelected ?? '';
    const index = rows.findIndex((row) => row.id === sel);
    const row = rows[index];
    const name = row?.display_label ?? sel;
    const items: PickerItem<string>[] = [
      { label: tr('Check now', '立即检查'), description: tr('ask the provider whether it works', '向服务商确认是否可用'), value: 'check' },
      ...(row?.env_var ? [] : [{ label: tr('Rename', '重命名'), value: 'rename' }]),
      row && !row.enabled
        ? { label: tr('Use again', '重新使用'), value: 'enable' }
        : { label: tr("Don't use for now", '暂不使用'), description: tr('keep it, but skip it until turned back on', '保留，但在重新启用之前跳过'), value: 'disable' },
      ...(index > 0 ? [{ label: tr('Move up', '上移'), value: 'up' }] : []),
      ...(index >= 0 && index < rows.length - 1 ? [{ label: tr('Move down', '下移'), value: 'down' }] : []),
      ...(row?.env_var ? [] : [{ label: tr('Remove', '移除'), description: tr('delete it from this machine', '从本机删除'), value: 'remove' }]),
      { label: tr('← Back', '← 返回'), value: 'back' },
    ];
    return (
      <Picker
        title={`${row && isKey(row) ? tr('Key', '密钥') : tr('Account', '账号')} "${name}"`}
        items={items}
        onSelect={(it) => {
          if (it.value === 'rename') {
            setPickerKind('acct_rename');
            return;
          }
          if (it.value === 'back') {
            setPickerKind('acct_list');
            return;
          }
          if (it.value === 'check') {
            pushSystem(tr(`Checking "${name}"…`, `正在检查“${name}”…`));
            void (async () => {
              const r = await client.check(sel);
              pushSystem(r.error
                ? tr(`Check failed: ${r.error}`, `检查失败：${r.error}`)
                : `"${name}": ${r.check?.result ?? tr('checked', '已检查')}${r.check?.message ? ` — ${r.check.message}` : ''}`);
              await refresh();
            })();
            return;
          }
          void (async () => {
            let r: { error?: string } = {};
            if (it.value === 'enable' || it.value === 'disable') r = await client.setEnabled(sel, it.value === 'enable');
            else if (it.value === 'up' || it.value === 'down') {
              const order = rows.map((x) => x.id);
              const to = it.value === 'up' ? index - 1 : index + 1;
              [order[index], order[to]] = [order[to], order[index]];
              r = await client.reorder(order);
            } else if (it.value === 'remove') {
              r = await client.remove(sel);
              if (!r.error) pushSystem(tr(`Removed "${name}".`, `已移除“${name}”。`));
            }
            if (r.error) pushSystem(r.error);
            await refresh();
            setPickerKind('acct_list');
          })();
        }}
        onCancel={() => setPickerKind('acct_list')}
      />
    );
  }

  if (kind === 'acct_rename') {
    const sel = accountSelected ?? '';
    const currentLabel = rows.find((row) => row.id === sel)?.display_label ?? sel;
    return (
      <LineInput
        label={tr(`Rename "${currentLabel}"`, `重命名“${currentLabel}”`)}
        hint={tr("Type a new name.", '请输入新名称。')}
        initial={currentLabel}
        onSubmit={(value) => {
          const nv = value.trim();
          if (!nv || nv === currentLabel) {
            setPickerKind('acct_action');
            return;
          }
          void (async () => {
            const r = await client.rename(sel, nv);
            if (!r.error) {
              setAccountSelected(sel);
              await refresh();
              setPickerKind('acct_list');
            } else {
              pushSystem(tr(`Rename failed: ${r.error ?? tr('unknown error', '未知错误')}`, `重命名失败：${r.error ?? tr('unknown error', '未知错误')}`));
            }
          })();
        }}
        onCancel={() => setPickerKind('acct_action')}
      />
    );
  }

  if (kind === 'acct_login_name') {
    return (
      <LineInput
        label={tr(`Add a ${provider} ${noun}`, `添加 ${provider} ${noun}`)}
        hint={tr("Optional name (e.g. Work). Leave blank to name it by its account or last four characters.", '名称可选（例如“工作”）。留空则以账号或末四位命名。')}
        onSubmit={(value) => {
          const name = value.trim();
          const m0 = methods[0]?.id ?? 'api_key';
          setAccountLogin({ name, method: m0 });
          setPickerKind(methods.length > 1 ? 'acct_login_method' : 'acct_login');
        }}
        onCancel={() => {
          setAccountLogin(null);
          setPickerKind('acct_list');
        }}
      />
    );
  }

  if (kind === 'acct_login_method') {
    const items: PickerItem<string>[] = methods.map((m) => ({
      label: m.label,
      value: m.id,
    }));
    return (
      <Picker
        title={tr(`Add to ${provider}`, `添加到 ${provider}`)}
        items={items}
        onSelect={(it) => {
          setAccountLogin({ name: accountLogin?.name ?? '', method: it.value });
          setPickerKind('acct_login');
        }}
        onCancel={() => {
          setAccountLogin(null);
          setPickerKind('acct_list');
        }}
      />
    );
  }

  if (kind === 'acct_login') {
    const name = accountLogin?.name ?? '';
    const method = accountLogin?.method ?? methods[0]?.id ?? 'api_key';
    return (
      <ProviderLoginFlow
        providerId={provider}
        accountLabel={name}
        method={method}
        label={methodLabel(method)}
        onDone={({ message }) => {
          pushSystem(message);
          setAccountLogin(null);
          void refresh();
          setPickerKind('acct_list');
        }}
        onCancel={() => {
          setAccountLogin(null);
          setPickerKind('acct_list');
        }}
      />
    );
  }

  return null;
}
