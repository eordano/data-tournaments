import "phoenix_html"
import {Socket} from "phoenix"
import {LiveSocket} from "phoenix_live_view"

const liveSocket = new LiveSocket("/live", Socket, {
  longPollFallbackMs: 2500,
  params: {_csrf_token: document.querySelector("meta[name='csrf-token']").content},
  dom: {
    onBeforeElUpdated(from, to) {
      if (from.tagName === "DETAILS" && to.tagName === "DETAILS") to.open = from.open
    },
  },
})
liveSocket.connect()
window.liveSocket = liveSocket
