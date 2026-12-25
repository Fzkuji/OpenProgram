import { readCliConfig, writeCliConfig } from '../utils/cliConfig.js';
import { DEFAULT_SETTING, isThemeSetting, ThemeSetting } from './themes.js';

export function loadThemeSetting(): ThemeSetting {
  const { theme } = readCliConfig();
  return theme && isThemeSetting(theme) ? theme : DEFAULT_SETTING;
}

export function saveThemeSetting(setting: ThemeSetting): void {
  writeCliConfig({ theme: setting });
}
