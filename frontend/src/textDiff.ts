/**
 * 字符级差异。
 *
 * 用途：AI 纠错左右对照时，把「改了哪几个字」直接标出来，
 * 而不是让人自己一行行比对。差异大的地方整段标红，差异小的只标变动的字。
 *
 * 只做一件事：给两段文字，返回左边和右边各自的片段序列，
 * 每段标上 equal / changed。渲染由调用方决定（React 里画 span）。
 *
 * 算法是 LCS（最长公共子序列）逐字符对齐。中文按字对齐，
 * 英文按字符对齐——这里不做分词，因为访谈稿以中文为主，
 * 分词反而会把「的」「了」这类高频字切得乱七八糟。
 */

export type DiffPart = {
  text: string
  /** equal=两边相同；changed=这一边变了（另一边不是这个字） */
  kind: 'equal' | 'changed'
}

export type DiffPair = {
  left: DiffPart[]
  right: DiffPart[]
  /** 变化字符数 / 左边总字符数，0–1。用于判断「差异是否很大」。 */
  ratio: number
  /** 差异是否很大（超过一半的字都变了），界面据此整段标红 */
  heavy: boolean
}

const MAX_LEN = 4000

/**
 * 逐字符 LCS 对齐。
 *
 * 对长句用 O(n*m) 的动态规划会吃内存（4000×4000 就 1600 万格），
 * 所以先剥掉公共前缀/后缀，中间不同的部分再做 DP。
 * 访谈句子通常几十字，剥完前缀后缀后剩下的往往只有几个字，DP 很小。
 */
export function diffText(before: string, after: string): DiffPair {
  const a = before ?? ''
  const b = after ?? ''
  if (a === b) {
    return {
      left: a ? [{ text: a, kind: 'equal' }] : [],
      right: b ? [{ text: b, kind: 'equal' }] : [],
      ratio: 0,
      heavy: false,
    }
  }

  // 太长就退化成「整段不同」，避免卡死界面
  if (a.length > MAX_LEN || b.length > MAX_LEN) {
    return {
      left: [{ text: a, kind: 'changed' }],
      right: [{ text: b, kind: 'changed' }],
      ratio: 1,
      heavy: true,
    }
  }

  // 剥公共前缀
  let start = 0
  while (start < a.length && start < b.length && a[start] === b[start]) start += 1
  // 剥公共后缀
  let endA = a.length
  let endB = b.length
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    endA -= 1
    endB -= 1
  }

  const midA = a.slice(start, endA)
  const midB = b.slice(start, endB)

  // 中间部分做 LCS，得到对齐后的操作序列
  const ops = lcsAlign(midA, midB)

  const leftParts: DiffPart[] = []
  const rightParts: DiffPart[] = []

  if (start > 0) {
    leftParts.push({ text: a.slice(0, start), kind: 'equal' })
    rightParts.push({ text: b.slice(0, start), kind: 'equal' })
  }

  // 把相邻同类片段合并，避免一个字符一个 span
  const push = (arr: DiffPart[], text: string, kind: DiffPart['kind']) => {
    if (!text) return
    const last = arr[arr.length - 1]
    if (last && last.kind === kind) last.text += text
    else arr.push({ text, kind })
  }

  for (const op of ops) {
    if (op.type === 'equal') {
      push(leftParts, op.ch, 'equal')
      push(rightParts, op.ch, 'equal')
    } else if (op.type === 'del') {
      push(leftParts, op.ch, 'changed')
    } else {
      push(rightParts, op.ch, 'changed')
    }
  }

  if (endA < a.length) {
    push(leftParts, a.slice(endA), 'equal')
    push(rightParts, b.slice(endB), 'equal')
  }

  const changedChars = leftParts
    .filter((p) => p.kind === 'changed')
    .reduce((n, p) => n + p.text.length, 0)
  const ratio = a.length > 0 ? changedChars / a.length : b.length > 0 ? 1 : 0

  return {
    left: leftParts,
    right: rightParts,
    ratio,
    // 一半以上的字都变了，就是「完全不相同」，界面两边都整段标红
    heavy: ratio >= 0.5,
  }
}

type Op = { type: 'equal' | 'del' | 'ins'; ch: string }

/** 对两段文字做 LCS 对齐，返回逐字符操作序列。 */
function lcsAlign(a: string, b: string): Op[] {
  const n = a.length
  const m = b.length
  if (n === 0) return [...b].map((ch) => ({ type: 'ins' as const, ch }))
  if (m === 0) return [...a].map((ch) => ({ type: 'del' as const, ch }))

  // dp[i][j] = a[i:] 与 b[j:] 的 LCS 长度
  const dp: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0))
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1])
    }
  }

  const ops: Op[] = []
  let i = 0
  let j = 0
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      ops.push({ type: 'equal', ch: a[i] })
      i += 1
      j += 1
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      ops.push({ type: 'del', ch: a[i] })
      i += 1
    } else {
      ops.push({ type: 'ins', ch: b[j] })
      j += 1
    }
  }
  while (i < n) {
    ops.push({ type: 'del', ch: a[i] })
    i += 1
  }
  while (j < m) {
    ops.push({ type: 'ins', ch: b[j] })
    j += 1
  }
  return ops
}

/**
 * 判断一句是否属于「冗余碎片」——只有一个语气词、拟声词、单字。
 *
 * 用户明确要求：像「嗯」「啊」这种本来就不该被识别成一句，
 * 应该在纠错阶段直接建议删除，而不是留着让人一句句读过去。
 *
 * 只判很短且全是虚词的情况，宁可漏判也不误删有内容的句子。
 */
const FILLER = /^[嗯啊哦呃唉哎诶欸呀吧呢嘛哈呵嘿喂噢喔呜诺]+$/
const PUNCT = /[，。；：、,.!?;:…\s"'“”‘’（）()【】\[\]—\-]/g

export function isFillerSentence(text: string): boolean {
  const t = (text ?? '').replace(PUNCT, '')
  if (!t) return false
  if (t.length > 4) return false
  return FILLER.test(t)
}
