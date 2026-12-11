/**
 * 发言人配色：同一条录音里，不同发言人必须一眼能分开。
 * 颜色按「出场顺序」分配（与花名册顺序一致），同一个人在所有句子/所有视图里同色。
 *
 * 这里**刻意不接 tokens.css 的语义色**：语义色（primary/danger/success）表达的是
 * "该不该点""成不成功"，而发言人颜色表达的是"这是谁"，两者混用会让界面失焦——
 * 看到橙色标签分不清是"第二个人"还是"警告"。
 *
 * 但色板要跟整体调性一致：降低饱和度、提高明度，做成一组"莫兰迪"式的淡彩，
 * 配暖白底不刺眼。八个颜色在色相上拉得足够开，相邻两人不会混淆。
 */
export type SpeakerColor = { bg: string; border: string; fg: string }

export const SPEAKER_PALETTE: SpeakerColor[] = [
  { bg: '#eef2fa', border: '#cdd8ec', fg: '#3a5a8c' }, // 靛蓝
  { bg: '#fbeee5', border: '#ecd0bd', fg: '#9c5528' }, // 陶橙
  { bg: '#f2eef9', border: '#dcd0ee', fg: '#6b4a9e' }, // 藕紫
  { bg: '#e9f3f1', border: '#c6ded9', fg: '#2f6b60' }, // 松青
  { bg: '#f9ecf0', border: '#eccfd8', fg: '#96435f' }, // 绛粉
  { bg: '#edf4ea', border: '#d0e2c9', fg: '#4a7040' }, // 苔绿
  { bg: '#f4efe7', border: '#e2d5c2', fg: '#7a5c3a' }, // 赭褐
  { bg: '#eef0f3', border: '#d3d7dd', fg: '#4e5560' }, // 石灰
]

function hash(text: string): number {
  let h = 0
  for (let i = 0; i < text.length; i += 1) h = (h * 31 + text.charCodeAt(i)) % 100000
  return h
}

/** `order` 传入当前录音的发言人顺序；不在里面的名字用稳定哈希兜底，刷新后不跳色。 */
export function speakerColor(name: string, order: string[]): SpeakerColor {
  const idx = order.indexOf(name)
  const slot = idx >= 0 ? idx : hash(name)
  return SPEAKER_PALETTE[slot % SPEAKER_PALETTE.length]
}
