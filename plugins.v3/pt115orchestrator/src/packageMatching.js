// 下标必须来自服务端原始排序，推荐项单独展示后不能重新编号。
export function candidateRows(row) {
  const best = row.recommendation
  const rows = row.candidates.map(function (item, index) {
    return {item, index, recommended: !!best && item.tmdb_id === best.tmdb_id &&
      item.media_type === best.media_type}
  })
  if (best && !rows.some(function (entry) { return entry.recommended })) {
    rows.unshift({item: best, index: -1, recommended: true})
  }
  return rows.sort(function (a, b) { return Number(b.recommended) - Number(a.recommended) || a.index - b.index })
}

export function selectionBody(row, index) {
  if (!row.revision || !Number.isInteger(index) || !row.candidates[index] ||
      row.candidates[index].verified !== true) return null
  return {object_id: row.object_id, selection: index, revision: row.revision}
}

export function syncBody(items, ids) {
  if (!ids.length || ids.length > 50 || !ids.every(function (id, index) {
    return ids.indexOf(id) === index && items.some(function (row) { return row.object_id === id })
  })) return null
  return {action: 'public_sync', object_ids: ids.slice()}
}

export function mergeSync(items, ids, updates) {
  if (updates.length !== ids.length || !syncBody(updates, ids)) throw new Error('同步结果不完整')
  const keys = updates.map(function (item) { return item.object_id })
  return items.map(function (row) {
    const index = keys.indexOf(row.object_id)
    return index < 0 ? row : updates[index]
  })
}
