/** What the page says about a stop it was asked for. */
import { showToast } from "@/lib/format-utils/toast";
import { translateText } from "@/lib/i18n";

export const sayStopRequested = () =>
  showToast(translateText("Stop requested. Cancelling the current operation…", "已请求停止，正在取消当前操作…"));

export const sayStopNotSent = () =>
  showToast(translateText("Could not send the stop request. Reconnect and try again.", "停止请求没有发出，请重新连接后再试。"), { tone: "error" });
