import { showPage } from '../../workspace'
import SceneMarket from '../SceneMarket.vue'

function mount(props) {
  showPage(SceneMarket, props)
}
export function renderSceneMarket() {
  mount()
}
function isMissingMarketId(marketId) {
  return marketId === undefined || marketId === null || marketId === '' ||
    String(marketId) === 'undefined' || String(marketId) === 'null'
}
export function renderSceneDetail(marketId) {
  // Issue #5002：缺 id 不再 String(undefined) 拼成 "undefined" 发请求；
  // 自愈回退场景市场并把 hash 改写为 #scene-market。
  if (isMissingMarketId(marketId)) {
    if (window.console && console.warn) {
      console.warn('[scene-detail] missing scene id, fallback to scene market', marketId)
    }
    try {
      if (window.history && window.history.replaceState) {
        window.history.replaceState({ view: 'scene-market', param: null }, '', '#scene-market')
      }
    } catch (e) {
      /* replaceState 在隐私模式等场景可能抛错，忽略 */
    }
    if (window.app && window.app.nav) {
      window.app.nav('scene-market')
      return
    }
    return renderSceneMarket()
  }
  mount({ initialDetailId: String(marketId) })
}
