import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ask } from './lib/ask'
import { missingLots } from './lib/missing'
import NumberField from './components/NumberField'
import { notify } from './lib/notice'
import { runs } from './lib/runs'
import { aiCost, dollars, shouldAsk, startedText } from './lib/spend'
import { stopRun, fetchLots, fetchLotCount, fetchAuctions, fetchCategories, fetchLotCategories, scanAuctions, importLots, importAllAuctions, flushClosed, refreshBids, reinspectNoComps, repriceUnpriced, fetchSettings, saveTargetRoi, saveMailerSize, saveGoldRules, saveDriveFrom, clearDriveFrom, setAuctionLive, addFavoriteHouse, removeFavoriteHouse, setAuctionHidden, fetchDismissed, undismissAuction, alertOnce, parseUtc } from './api'
import { fetchNeverRules } from './api'
import { auctionClosed } from './lib/pacing'
import { houseRatioLabel, houseRatioTitle } from './lib/calibration'
import { initialView, saveView, viewFromHash, viewUrl } from './lib/view'
import { queueCount } from './lib/queue'
import { unpricedAcross } from './lib/pricing'
import { CLOSING_WINDOWS, closesWithin, isGoldMine, isOverBidLimit, isOverMaxBid } from './lib/filters'
import { matchCountFor, importLabel as matchLabel } from './lib/matching'
import QueueView from './components/QueueView'
import { installTracking, track } from './lib/track'
import LotTable from './components/LotTable'
import StatusBar from './components/StatusBar'
import useMediaQuery from './useMediaQuery'
import NeverListEditor from './components/NeverListEditor'
import Notice from './components/Notice'
import ConfirmDialog from './components/ConfirmDialog'
import { farAuctionIds, keptForGold } from './lib/drive'
import { CarIcon, formatDrive } from './components/DriveFrom'

// The Filters panel's three groups. Module-level so they are not rebuilt
// on every render of a component that re-renders on every bid.
const panelGroup = { border: 0, margin: 0, padding: 0, minWidth: 0,
                     display: 'flex', flexDirection: 'column', gap: 6 }
const panelLegend = { padding: 0, marginBottom: 2, fontSize: 11,
                      textTransform: 'uppercase', letterSpacing: '0.06em',
                      color: 'var(--muted)' }
const panelRow = { display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }

// The inventory filters, and what each starts at. A view keeps its own
// set: tightening Live no longer tightens My Inventory. Module
// level so a default is the same object every render - a fresh [] or {}
// each time would re-run every effect that depends on it.
// "Houston, TX", "TX" or "—": a sale with no city printed ", TX".
// A drive time worth printing: only for sales you'd actually drive to - 45
// minutes, the same reach as the pickup info (services/pickup.py). "22 h
// drive" on a ship-only sale is noise. The sort still uses every time.
const MAX_DRIVE_MINUTES = 45
const nearEnough = (a) => !a.ship_only && a.drive_minutes != null && a.drive_minutes <= MAX_DRIVE_MINUTES
const placeOf = (a) => [a.city, a.state].filter(Boolean).join(', ') || '—'
// When an auction closes, to the minute: you sort and plan by it.
const CLOSE_FMT = new Intl.DateTimeFormat(undefined, { month: 'numeric', day: 'numeric', hour: 'numeric', minute: '2-digit' })
const closeTime = (d) => CLOSE_FMT.format(parseUtc(d))

const FILTER_DEFAULTS = {
  selectedAuctions: [],
  categoryFilter: '',
  filters: { boloOnly: false, flaggedOnly: false },
  goldOnly: false,
  hideLowValue: true,
  lowValueCutoff: 25,
  hideHardShip: true,
  hideNoUsShip: true,
  hideClosed: true,
  hideOverMax: true,
  hideOverBid: true,
  maxBidLimit: 500,
  closingHours: 0,
  hideFar: true,
  maxDriveMinutes: 45,
  hidePowered: true,
  hideNever: true,
  cheapMediaOnly: false,
  maxPerItem: '0.40',
  showHiddenLots: false,
}

// Where a view's defaults differ from the inventory's. Live starts with
// every box unchecked: while bidding, a lot you can't see is a lot you
// can't react to. The filters are all still there to switch on.
const VIEW_FILTER_DEFAULTS = {
  live: {
    hideLowValue: false, hideHardShip: false, hideNoUsShip: false, hideClosed: false,
    hideOverMax: false, hideOverBid: false, hideFar: false, hidePowered: false, hideNever: false,
  },
}

export default function App() {
  const isMobile = useMediaQuery('(max-width: 768px)')
  // Two jobs, two screens: finding auctions vs working through what you've
  // imported. Mixing them on one page made both harder to read.
  // Which tab you were on survives a refresh. Reloading mid-way through
  // working an inventory list and landing back on Auctions means finding
  // your place again every time.
  //
  // The URL is the source of truth, so a link to #items opens there and
  // back/forward move between tabs. localStorage is the fallback for the
  // bare URL with no hash - a bookmark to the root still returns you to
  // the tab you last used. Storage access is guarded throughout because it
  // throws outright in some privacy modes rather than returning null.
  const [view, setView] = useState(
    () => initialView(window.location.hash, window.localStorage))
  // Per-view filters: Live keeps its own set, My Inventory
  // another. The Auctions tab writes into the inventory's set, so its
  // "View this auction" buttons still land on what they chose.
  const [viewFilters, setViewFilters] = useState({})
  const filterView = view === 'live' ? view : 'items'
  const filterViewRef = useRef(filterView)
  filterViewRef.current = filterView
  const filterSetters = useRef({})
  function viewFilter(name) {
    const value = viewFilters[filterView]?.[name]
      ?? VIEW_FILTER_DEFAULTS[filterView]?.[name] ?? FILTER_DEFAULTS[name]
    if (!filterSetters.current[name]) {
      // One setter per filter for the life of the app, like useState's:
      // it writes to whichever view is open when it is called.
      filterSetters.current[name] = (next) => setViewFilters((prev) => {
        const key = filterViewRef.current
        const cur = prev[key]?.[name] ?? VIEW_FILTER_DEFAULTS[key]?.[name] ?? FILTER_DEFAULTS[name]
        const val = typeof next === 'function' ? next(cur) : next
        return { ...prev, [key]: { ...prev[key], [name]: val } }
      })
    }
    return [value, filterSetters.current[name]]
  }

  // First sync REPLACES the history entry; later ones push. Pushing on
  // mount would put the hash-less URL behind us, so the first Back press
  // would appear to do nothing instead of leaving the page.
  // Usage tracking: one delegated listener counts every button and
  // checkbox by label; filters, sorts and view changes report themselves.
  // Recorded to this app's own backend, never a third party.
  useEffect(() => installTracking(document), [])

  const viewSynced = useRef(false)
  // The tabs, each holding its views. Which tab is open is read off the
  // view; a tab reopens on whichever of its views was used last. The queue
  // is a tab of its own: it holds every job - scans and imports as much as
  // pricing - so it belongs to neither Auctions nor Inventory.
  const TABS = [
    { key: 'auctions', label: 'Auctions', views: ['auctions', 'saved'] },
    { key: 'inventory', label: 'Inventory', views: ['items', 'live'] },
    { key: 'queue', label: 'Queue', views: ['queue'] },
  ]
  const lastViewIn = useRef({ auctions: 'auctions', inventory: 'items', queue: 'queue' })
  // How much is in the queue, for its pill. The status bar already polls
  // every second; setting the same number again doesn't re-render.
  const [queueN, setQueueN] = useState(0)
  const refreshRef = useRef(null)
  const onStatus = useCallback((s) => {
    setQueueN(queueCount(s))
    // An auction finished while others are still going: fetch its new prices
    // now. When everything is finished the bar's onQuiet does it.
    if (runs.update(s).length && queueCount(s)) refreshRef.current?.()
  }, [])
  useEffect(() => {
    saveView(view, window.localStorage)
    const tab = TABS.find((t) => t.views.includes(view))
    if (tab) lastViewIn.current[tab.key] = view
    // Only a real tab switch is worth a row. This effect also runs on mount
    // (twice, in dev) and that is not the user doing anything.
    if (viewSynced.current) track('view', { view })
    // Compared as written, not as read: an old #priced link reads as the
    // inventory, and the address bar should say where you actually are.
    if (window.location.hash.replace(/^#/, '') !== view) {
      const url = viewUrl(view, window.location)
      if (viewSynced.current) window.history.pushState(null, '', url)
      else window.history.replaceState(null, '', url)
    }
    viewSynced.current = true
  }, [view])

  // Back and forward change the hash without re-rendering us, so follow it.
  useEffect(() => {
    const follow = () => {
      const next = viewFromHash(window.location.hash)
      if (next) setView(next)
    }
    window.addEventListener('hashchange', follow)
    window.addEventListener('popstate', follow)
    return () => {
      window.removeEventListener('hashchange', follow)
      window.removeEventListener('popstate', follow)
    }
  }, [])
  const [auctions, setAuctions] = useState([])
  // Which imported auctions the items view shows — an array, not one id,
  // so several can be ticked and read together. Empty = all of them.
  const [selectedAuctions, setSelectedAuctions] = viewFilter('selectedAuctions')
  // Items-view category filter ('' = every category), and the categories
  // actually present in the database with their enrichable counts.
  const [categoryFilter, setCategoryFilter] = viewFilter('categoryFilter')
  const [lotCategories, setLotCategories] = useState([])
  const [lots, setLots] = useState([])
  const [filters, setFilters] = viewFilter('filters')
  const [goldOnly, setGoldOnly] = viewFilter('goldOnly')
  // Gold is NOT in `filters`, deliberately. loadLots depends on that whole
  // object, so a gold toggle living in it refetched every page - which is
  // what made a comparison cost a round trip. Its own state, applied in the
  // browser, is what makes the toggle free.
  const [hideLowValue, setHideLowValue] = viewFilter('hideLowValue')
  const [lowValueCutoff, setLowValueCutoff] = viewFilter('lowValueCutoff')
  // HARD-ship lots (furniture, appliances) rarely clear the ROI bar and
  // cost the most to move — hidden by default, one click to see them.
  const [hideHardShip, setHideHardShip] = viewFilter('hideHardShip')
  // A Canadian house that has said it won't ship into the US: its lots can
  // be won but never received. Hidden by default, one click to see them.
  const [hideNoUsShip, setHideNoUsShip] = viewFilter('hideNoUsShip')
  // Closed auctions can't be bid on — hide their lots by default, but
  // keep them reachable: the enrichment work is still useful history.
  const [hideClosed, setHideClosed] = viewFilter('hideClosed')
  // On by default: a lot whose bid has passed its ceiling cannot be bought
  // profitably, and at any moment that is most of the catalogue. It stays a
  // box rather than a silent rule because it removes 4 lots in every 5, and
  // an inventory that shrinks by 82% with no way back reads as a fault.
  const [hideOverMax, setHideOverMax] = viewFilter('hideOverMax')
  // The most the user will bid on anything, whatever it could resell for.
  const [hideOverBid, setHideOverBid] = viewFilter('hideOverBid')
  const [maxBidLimit, setMaxBidLimit] = viewFilter('maxBidLimit')
  // Only lots closing within this many hours; 0 shows them all.
  const [closingHours, setClosingHours] = viewFilter('closingHours')
  // Pickup auctions too far to drive to. On at 45 minutes; does nothing
  // until a drive-from address is saved (the times come from it). Lots of
  // an auction with no drive time yet are kept - unknown is not far.
  const [hideFar, setHideFar] = viewFilter('hideFar')
  const [maxDriveMinutes, setMaxDriveMinutes] = viewFilter('maxDriveMinutes')
  // On by default: the only thing that matters about a saw or a compressor
  // is whether the motor runs, and that is exactly what a listing photo
  // cannot show. Not a judgement about the tools - a judgement about what
  // can be checked before bidding.
  const [hidePowered, setHidePowered] = viewFilter('hidePowered')
  // Kinds of thing the user does not buy at all (the never list - the
  // inverse of BOLO). The rules live in the database so they can be added
  // without a deploy; the server stamps never_label on each lot it covers.
  const [hideNever, setHideNever] = viewFilter('hideNever')
  // Bulk media priced by the piece. A pile of discs is only worth buying by
  // the item, and the ask alone cannot say - the count comes off the
  // seller's own title (backend services/media_lots.py).
  const [cheapMediaOnly, setCheapMediaOnly] = viewFilter('cheapMediaOnly')
  const [maxPerItem, setMaxPerItem] = viewFilter('maxPerItem')
  const [neverRules, setNeverRules] = useState([])
  const [neverOpen, setNeverOpen] = useState(false)
  // The Filters panel. Closed by default: its contents are set once and
  // then looked past, which is the reason they moved in there.
  const [filtersOpen, setFiltersOpen] = useState(false)
  // Every in-flight action (a scan, a flush, a "how many?" count-before-
  // confirm) gets its OWN key here, so one running action never disables
  // an unrelated button — clicking "Import" while a scan is still going,
  // or starting a second scan on a different platform, just queues both.
  // Only re-clicking the SAME key while it's already running is a no-op.
  // busy is the map (key -> label, for the status list); busyRef is its
  // synchronous mirror, because state updates land too late to stop a
  // fast double-click that fires before the first render commits.
  const [busy, setBusy] = useState({})
  const busyRef = useRef({})
  const beginBusy = (key, label) => {
    busyRef.current = { ...busyRef.current, [key]: label }
    setBusy(busyRef.current)
  }
  const endBusy = (key) => {
    const { [key]: _drop, ...rest } = busyRef.current
    busyRef.current = rest
    setBusy(busyRef.current)
  }
  const runBusy = (key, label, fn) => async (...args) => {
    if (busyRef.current[key]) return
    beginBusy(key, label)
    try {
      return await fn(...args)
    } finally {
      endBusy(key)
    }
  }
  const anyBusy = Object.keys(busy).length > 0
  // Scan filters — mirrors hibid.com's own search options
  const [categories, setCategories] = useState([])
  // Names of every auction we've seen this session. The visible `auctions`
  // list gets replaced by scan results, but lots can belong to any auction —
  // without this they'd render as "—" (looking unattached).
  const [auctionIndex, setAuctionIndex] = useState({})
  const [auctionLimit, setAuctionLimit] = useState(50)
  // Collapsed section headers in the auction search list (watched houses,
  // discovered). Imported auctions have their own tab now, so the scan
  // results you came here to read are never pushed below the fold.
  const [collapsedSections, setCollapsedSections] = useState([])
  const toggleSection = useCallback((key) => {
    setCollapsedSections((prev) =>
      prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key])
  }, [])
  const [scan, setScan] = useState({
    search_text: '', category_id: -1, auction_type: 'ALL',
    status: 'OPEN', zip: '', radius_miles: 25,
  })
  const [hideUnshippable, setHideUnshippable] = useState(true)
  const [showHiddenLots, setShowHiddenLots] = viewFilter('showHiddenLots')
  const [importedRows, setImportedRows] = useState({})
  // Where drive times are measured from (null until saved), and whether the
  // server can measure them at all.
  const [driveFrom, setDriveFrom] = useState(null)
  const [driveAvailable, setDriveAvailable] = useState(false)
  // Target ROI % for the GOLD MINE verdict — DB-backed, editable inline.
  const [targetRoi, setTargetRoi] = useState('')
  // The mailer a lot must fit to be a gold mine, inches - DB-backed too.
  const [mailerW, setMailerW] = useState('')
  const [mailerL, setMailerL] = useState('')
  // Which rules make a gold mine - the user's switches, DB-backed.
  const [goldRules, setGoldRules] = useState(null)
  useEffect(() => {
    fetchSettings().then((s) => {
      setTargetRoi(String(s.target_roi_pct))
      if (s.mailer_size) {
        setMailerW(String(s.mailer_size.width))
        setMailerL(String(s.mailer_size.length))
      }
      if (s.gold_rules) setGoldRules(s.gold_rules)
      setDriveFrom(s.drive_from || null)
      setDriveAvailable(Boolean(s.drive_times_available))
    }).catch(console.error)
  }, [])

  const [lotTotal, setLotTotal] = useState(0)
  const [lotsLoadState, setLotsLoadState] = useState('loading')
  // Unscoped total for the tab label - lotTotal follows the filters in
  // view, and a tab label that changed with the filters read as a bug.
  const [tabCounts, setTabCounts] = useState({ items: null })
  const loadTabCounts = useCallback(() => {
    fetchLotCount({})
      .then((all) => setTabCounts({ items: all.total }))
      .catch(console.error)
  }, [])
  useEffect(() => { loadTabCounts() }, [loadTabCounts])
  const loadGen = useRef(0)
  // lot_id -> timestamp of the user's last enrich/inspect on it; these rows
  // are exempt from hide filters so the result can actually be read.
  const touchedRef = useRef({})
  const markTouched = useCallback((lotId) => {
    touchedRef.current[lotId] = Date.now()
  }, [])

  // The auctions switched live (Live Auction mode).
  const liveIds = useMemo(
    () => Object.values(importedRows).filter((a) => a.live).map((a) => a.id),
    [importedRows])
  const liveKey = liveIds.join(',')

  const loadLots = useCallback(() => {
    // The Live view loads only the live auctions - and nothing at all when
    // none is live, since no auction ids would otherwise mean every lot.
    const liveView = view === 'live'
    const scope = liveView
      ? (selectedAuctions.length ? liveIds.filter((id) => selectedAuctions.includes(id)) : liveIds)
      : selectedAuctions
    if (liveView && !scope.length) {
      ++loadGen.current
      setLots([])
      setLotTotal(0)
      setLotsLoadState('ok')
      return
    }
    const args = {
      auctionIds: scope,
      category: categoryFilter || undefined,
      boloOnly: filters.boloOnly,
      // roiStatus is deliberately NOT sent: it is applied in the browser
      // (lib/filters.isGoldMine), so toggling it costs no round trip.
      // Every lot is fetched either way; this only chooses what is shown.
      flaggedOnly: filters.flaggedOnly,
    }
    // Pages of 2000, fetched AT ONCE rather than one after another. One
    // 6000-row payload crashed phone tabs, so the paging stays; chaining it
    // did not have to - 4,661 lots took three round trips end to end, five
    // seconds before the list was whole. The count says how many pages
    // there are, so they all go out together and land in order.
    // The generation counter aborts a stale load when the user switches
    // auction or filters mid-flight. A failed page retries twice with
    // backoff (the server can be busy mid-enrichment); only then does the
    // view admit defeat — silently showing an empty list read as
    // "Nothing imported yet", which was a lie.
    const gen = ++loadGen.current
    setLotsLoadState('loading')
    const PAGE = 2000
    const fetchPage = (offset, attempt = 0) =>
      fetchLots({ ...args, offset }).catch((e) => {
        if (gen !== loadGen.current) return []
        if (attempt < 2) {
          return new Promise((res) => setTimeout(
            () => res(fetchPage(offset, attempt + 1)), 4000 * (attempt + 1)))
        }
        console.error(e)
        throw e
      })

    fetchLotCount(args).then((r) => {
      if (gen !== loadGen.current) return
      setLotTotal(r.total)
      const pages = Math.max(1, Math.ceil(r.total / PAGE))
      const slots = new Array(pages).fill(null)
      let failedFirst = false
      return Promise.all(Array.from({ length: pages }, (_, i) =>
        fetchPage(i * PAGE).then((rows) => {
          if (gen !== loadGen.current) return
          slots[i] = rows
          // Paint what has landed, in page order, as it lands.
          setLots(slots.filter(Boolean).flat())
          setLotsLoadState('ok')
        }).catch(() => { if (i === 0) failedFirst = true })))
        .then(() => {
          if (gen === loadGen.current && failedFirst) setLotsLoadState('error')
        })
    }).catch((e) => {
      if (gen !== loadGen.current) return
      console.error(e)
      setLotsLoadState('error')
    })
  }, [selectedAuctions, categoryFilter, filters, view, liveKey])  // eslint-disable-line react-hooks/exhaustive-deps

  // Live Auction mode: every minute, the live auctions' lots (only theirs,
  // within the current view and filters) are fetched again and swapped in,
  // and the auction rows too, for "updated Ns ago". The worker does the
  // HiBid reading on the same minute; this just picks up what it wrote.
  useEffect(() => {
    if (!liveIds.length || !['items', 'live'].includes(view)) return undefined
    const inScope = selectedAuctions.length
      ? liveIds.filter((id) => selectedAuctions.includes(id)) : liveIds
    // One at a time, and not from a hidden tab: overlapping polls are what
    // used up the backend's connection pool (see StatusBar).
    let inFlight = false
    const tick = async () => {
      if (inFlight || document.hidden) return
      inFlight = true
      try {
        if (inScope.length) {
          const fresh = await fetchLots({
            auctionIds: inScope, category: categoryFilter || undefined,
            boloOnly: filters.boloOnly, flaggedOnly: filters.flaggedOnly,
          })
          const ids = new Set(inScope)
          setLots((prev) => [...prev.filter((l) => !ids.has(l.auction_id)), ...fresh])
        }
        rememberAuctions(await fetchAuctions(), { full: true })
      } catch (e) {
        console.error(e)   // a missed minute is not worth a popup
      } finally {
        inFlight = false
      }
    }
    const t = setInterval(tick, 60000)
    return () => clearInterval(t)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [liveKey, view, selectedAuctions, categoryFilter, filters])

  // Accumulate imported auctions as FULL rows, separately from the visible
  // list: scans replace `auctions` with whatever HiBid returned, and your
  // imported auctions must stay pinned on screen (and in the items-tab
  // dropdown) regardless. `full` marks a complete GET /auctions payload —
  // only then do we prune entries the server no longer has.
  const rememberAuctions = useCallback((list, { full = false } = {}) => {
    setAuctionIndex((prev) => {
      const next = { ...prev }
      for (const a of list) next[a.id] = a.name
      return next
    })
    setImportedRows((prev) => {
      const next = { ...prev }
      for (const a of list) if (a.lots_imported > 0) next[a.id] = a
      if (full) {
        const present = new Set(list.map((a) => a.id))
        for (const id of Object.keys(next)) {
          if (!present.has(Number(id))) delete next[id]
        }
      }
      return next
    })
    return list
  }, [])

  useEffect(() => {
    fetchAuctions()
      .then((list) => rememberAuctions(list, { full: true }))
      .then(setAuctions).catch(console.error)
  }, [rememberAuctions])
  useEffect(() => { fetchCategories().then(setCategories).catch(console.error) }, [])
  const loadLotCategories = useCallback(() => {
    fetchLotCategories().then(setLotCategories).catch(console.error)
  }, [])
  useEffect(() => { loadLotCategories() }, [loadLotCategories])
  useEffect(() => { loadLots() }, [loadLots])
  // The never list is small and changes only when the user edits it, so it
  // loads once. Editing it changes which lots carry a never_label, which
  // only the server knows - so a change reloads the lots too.
  const loadNeverRules = useCallback(
    () => fetchNeverRules().then(setNeverRules).catch(() => setNeverRules([])), [])
  useEffect(() => { loadNeverRules() }, [loadNeverRules])
  const onNeverChanged = useCallback(
    async () => { await loadNeverRules(); loadLots() }, [loadNeverRules, loadLots])

  const scanIsAnywhere = Number(scan.radius_miles) === -1

  const handleScan = runBusy('scan-hibid', 'Scanning HiBid…', async () => {
    try {
      const found = await scanAuctions({
        ...scan,
        zip: scan.zip || undefined,
        category_id: Number(scan.category_id),
        radius_miles: Number(scan.radius_miles),
        // "Anywhere" without a status limit returns every auction on HiBid —
        // keep it bounded to auctions closing soon instead.
        status: scanIsAnywhere ? 'CLOSING' : scan.status,
      })
      rememberAuctions(found)
      setAuctions(found)
      setAuctionLimit(50)
    } catch (e) { alertOnce(e.message) }
  })

  // Called when the status bar sees the server go idle — pull fresh data so
  // finished imports/enrichments appear without a manual refresh.
  // Pull fresh auction stats and merge them into whatever is on screen, so
  // counts update after an import/enrichment without wiping scan results.
  const syncAuctionStats = useCallback(async () => {
    const fresh = await fetchAuctions()
    rememberAuctions(fresh, { full: true })
    runs.forgetFinished()
    const byId = Object.fromEntries(fresh.map((a) => [a.id, a]))
    setAuctions((prev) => {
      if (!prev.length) return fresh
      // Update rows in place AND drop the ones the server no longer lists —
      // an auction missing from the full listing has closed (or been
      // purged), and keeping it made the list fill with dead auctions the
      // longer the tab stayed open.
      return prev.filter((a) => byId[a.id]).map((a) => ({ ...a, ...byId[a.id] }))
    })
  }, [rememberAuctions])

  const refreshAll = useCallback(() => {
    syncAuctionStats().catch(console.error)
    loadLotCategories()
    loadLots()
    loadTabCounts()
  }, [loadLots, loadLotCategories, syncAuctionStats, loadTabCounts])
  refreshRef.current = refreshAll

  function setScanField(field, value) {
    setScan((prev) => ({ ...prev, [field]: value }))
  }

  // When the scan had a category and/or a keyword active, Import pulls
  // only matching lots — matchCountFor/importLabel (lib/matching.js) know
  // when a stored count still applies to the filter combo on screen.
  const scanCategoryId = Number(scan.category_id)
  const scanCategoryName = categories.find((c) => c.id === scanCategoryId)?.name
  const scanSearchText = scan.search_text.trim()

  // The stored count is only meaningful for the exact filter it was
  // counted under — used to gate "Import all" past auctions known empty.
  const hasCategoryCount = (a) =>
    scanCategoryId !== -1 &&
    matchCountFor(a, scanCategoryId, '') != null

  // On an auction already imported, "Import" read as a mystery beside View:
  // it fetches the lots still missing, so it says that - and goes away
  // once nothing is missing.
  function importButtonLabel(a) {
    if (!a.lots_imported) return importLabel(a)
    if (missingLots(a) > 0) {
      return `Import ${missingLots(a).toLocaleString()} missing`
    }
    return null
  }

  function importLabel(a) {
    return matchLabel(a, {
      categoryId: scanCategoryId, categoryName: scanCategoryName,
      searchText: scanSearchText, mobile: isMobile,
    })
  }

  // The auction row's own summary line: "· 4 matching "pyrex"", "· 9 in
  // Antiques", both, or nothing when no count applies right now.
  function matchCaption(a) {
    const count = matchCountFor(a, scanCategoryId, scanSearchText)
    if (count == null) return ''
    const parts = []
    if (scanCategoryId !== -1) parts.push(`in ${scanCategoryName ?? 'category'}`)
    if (scanSearchText) parts.push(`matching "${scanSearchText}"`)
    return ` · ${count} ${parts.join(' ')}`
  }

  // categoryId/searchText default to the last scan's filters (the
  // auctions-tab flow); pass categoryId=-1 to import the full catalog
  // regardless — the items-tab "import the rest" button must not silently
  // inherit a stale category or keyword filter.
  // Imports run on the worker now: holding the request open while HiBid
  // paged through a 1,200-lot catalog was a timeout with a progress bar,
  // and closing the tab cancelled the import mid-save.
  // stay: started from the inventory itself ("Import N missing" in an
  // auction's header) - import and leave the view as it is. Narrowing to
  // that one auction was undone by "Show every auction" 7 times out of 8.
  async function handleImport(auctionId, categoryId = scanCategoryId,
                              searchText = scanSearchText, { stay = false } = {}) {
    const target = auctions.find((a) => a.id === auctionId)
    if (target?.ships_to_us === false
        && !await ask(`${target.name} has said it doesn't ship to the US — anything `
                           + 'won there can\'t be received. Import anyway?')) return
    try {
      await importLots(auctionId, categoryId, searchText)
      if (stay) {
        notify(`Importing the missing lots${target ? ` from ${target.name}` : ''} - progress shows in the top bar.`)
        return
      }
      setSelectedAuctions([auctionId])
      setView('items')
      notify(`Importing in the background — progress shows in the top bar, `
            + `and the items appear here when it finishes.`)
    } catch (e) { alertOnce(e.message) }
  }

  async function handleSaveGoldRules() {
    if (!goldRules) return
    const lb = Number(goldRules.max_weight_lb)
    const usd = Number(goldRules.min_profit_usd)
    if (!(lb > 0) || !(usd >= 0)) { notify('Enter a weight limit and a minimum profit, e.g. 10 lb and $10.'); return }
    try {
      const r = await saveGoldRules({ ...goldRules, max_weight_lb: lb, min_profit_usd: usd })
      setGoldRules(r.gold_rules)
      notify(`Gold mine rules saved. Re-grading ${r.regrading} items — takes a few seconds.`)
    } catch (e) { alertOnce(e.message) }
  }
  const setRule = (key, value) => setGoldRules((r) => ({ ...r, [key]: value }))

  async function handleSaveMailer() {
    const w = Number(mailerW)
    const l = Number(mailerL)
    if (!w || !l) { notify('Enter the mailer size in inches, e.g. 14.5 by 20.'); return }
    try {
      const r = await saveMailerSize(w, l)
      notify(`Mailer set to ${r.mailer_size.width} x ${r.mailer_size.length} in. Re-grading ${r.regrading} items — takes a few seconds.`)
    } catch (e) { alertOnce(e.message) }
  }

  async function handleSaveRoi() {
    const pct = Number(targetRoi)
    if (!pct || pct < 1) { notify('Enter a target ROI percent, e.g. 150.'); return }
    try {
      const r = await saveTargetRoi(pct)
      notify(`Target ROI set to ${r.target_roi_pct}%. Re-grading ${r.regrading} items — takes a few seconds.`)
    } catch (e) { alertOnce(e.message) }
  }

  async function handleRefreshBids() {
    // The gold mines only, lot by lot: they're what a bid decision rests on
    // (the user's call, 2026-11-27). No popup on success — the status bar
    // showing the job IS the feedback.
    try {
      const r = await refreshBids({ goldOnly: true })
      if (!r.queued) notify(r.reason === 'no open gold mines to refresh'
        ? 'No open gold mines to refresh.' : `Nothing to refresh: ${r.reason}.`)
    } catch (e) { alertOnce(e.message) }
  }

  // The comps-only first pass. Every unpriced item in an open auction gets
  // a sold-comps lookup on its title as-is - no AI, so no per-item charge;
  // the cost is one SoldComps request per item against the plan. Items
  // keep their pending status, so "Price the unpriced" can still add the
  // condition judgement later, and only on the ones worth it.
  async function handleCompsOnly() {
    // Scoped to what is on screen - the ticked auctions and the category
    // dropdown - so the request count quoted is the one the user meant.
    // Unscoped, a production dry run came back with 8,262 lots.
    const where = [selectedAuctions.length ? `${selectedAuctions.length} selected auction(s)` : 'all open auctions',
                   categoryFilter ? `category "${categoryFilter}"` : null,
                   closingHours ? `closing ${CLOSING_WINDOWS.find((w) => w.hours === closingHours)?.label}` : null].filter(Boolean).join(', ')
    return compsFor({ auctionIds: selectedAuctions, category: categoryFilter, closesWithinHours: closingHours }, where)
  }

  // One auction's "Price N" button: the same comps pass, just that auction.
  // Pricing the saved auctions one at a time was the second-biggest click
  // cluster in the usage log: 17 of 21 "Price N" presses arrived in runs of
  // seven, four, four and two within two minutes. The backend already took
  // a list of auction ids, so one press does the run.
  function handleCompsAllSaved() {
    const { ids } = unpricedAcross(importedAuctions, isClosed)
    if (!ids.length) { notify('Every saved auction is already priced.'); return }
    return compsFor({ auctionIds: ids },
                    `${ids.length} saved auction${ids.length === 1 ? '' : 's'}`)
  }

  function handleCompsAuction(auctionId) {
    const a = importedRows[auctionId] || auctions.find((x) => x.id === auctionId)
    return compsFor({ auctionIds: [auctionId] }, `"${a?.name ?? 'this auction'}"`)
  }

  // The default way to price: sold comps on each lot's own title, no AI.
  // AI is the second step, for the lots worth a closer look.
  async function compsFor(auctionsInScope, where) {
    // Lots over your bid limit are out of view, so they're not priced either.
    const scope = { ...auctionsInScope, maxNextBid: hideOverBid ? maxBidLimit : null }
    try {
      const peek = await repriceUnpriced({ ...scope, dryRun: true })
      if (!peek.repricing) {
        notify(peek.skipped_wont_be_gold
          ? `Nothing to price: the ${peek.skipped_wont_be_gold} unpriced items in view can't be gold mines under your rules (size, weight or luxury watch).`
          : 'Every item in view already has a value.')
        return
      }
      const msg = `Look up sold comps for ${peek.repricing} unpriced items (${where}), using their `
        + `auction titles as-is?\n\nNo AI cost. At most ${peek.requests_estimate ?? peek.repricing} `
        + `SoldComps requests against your plan - identical titles share one. `
        + `Afterwards, "AI check" can add a condition check to the ones worth it. `
        + `Progress shows in the bar at the top.`
        + (peek.skipped_wont_be_gold
          ? `\n\n${peek.skipped_wont_be_gold} more are left out: they can't be gold mines under your rules (size, weight or luxury watch).`
          : '')
      if (shouldAsk({ lookups: peek.repricing })
          && !await ask(msg, { confirmLabel: 'Price with comps' })) return
      const r = await repriceUnpriced(scope)
      notify(startedText({ pricing: r.repricing, skipped: r.skipped_wont_be_gold }),
             r.job_id ? { label: 'Stop', onClick: () => stopRun({ jobId: r.job_id })
               .then(() => notify('Stopped. What was already finished is kept.'))
               .catch((e) => alertOnce(e.message)) } : null)
      loadLots()
    } catch (e) { alertOnce(e.message) }
  }

  async function handleInspectNoValue() {
    try {
      const peek = await reinspectNoComps(true)
      if (!peek.lots) { notify('Every enriched item in an open auction already has a value.'); return }
      const cost = aiCost(peek.lots, 0.01)
      const msg = `Price ${peek.lots} items individually — the ones with no value yet?\n\n`
        + `AI reads each one's full-size photo, identifies the items, and prices `
        + `them (real comps first, its own estimate as fallback). Roughly ${dollars(cost)} `
        + `of API usage. Progress shows in the bar at the top.`
      if (shouldAsk({ cost }) && !await ask(msg, { confirmLabel: 'Price with AI' })) return
      const r = await reinspectNoComps()
      notify(`Inspecting ${r.queued} items, about ${dollars(aiCost(r.queued, 0.01))}. Cancel is in the bar at the top.`)
    } catch (e) { alertOnce(e.message) }
  }

  async function handleFlushClosed() {
    try {
      const peek = await flushClosed(true)
      if (!peek.lots) { notify('No items from closed auctions to flush.'); return }
      const msg = `Permanently delete ${peek.lots} items from closed auctions?\n\n`
        + `Their enrichment results (the AI calls you paid for) are deleted `
        + `with them. This can't be undone.`
      if (!(await ask(msg, { confirmLabel: `Delete ${peek.lots.toLocaleString()} items`, danger: true }))) return
      beginBusy('flush', 'Flushing closed items…')   // moves on from "Counting…"
      const r = await flushClosed()
      notify(`Flushed ${r.lots} items`
            + (r.auctions ? ` and removed ${r.auctions} empty closed auctions` : '')
            + '.')
      refreshAll()
    } catch (e) { alertOnce(e.message) }
  }

  function openAuctionItems(auctionId) {
    setSelectedAuctions([auctionId])
    setView('items')
  }

  const toggleAuctionSelected = useCallback((id) => {
    setSelectedAuctions((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id])
  }, [])

  function handleLotUpdated(updated) {
    setLots((prev) => {
      const i = prev.findIndex((l) => l.lot_id === updated.lot_id)
      if (i === -1) return prev
      // A poll tick that changed nothing must not change state: replacing
      // the array re-copies and re-sorts every lot on screen, and during a
      // long inspection those no-op ticks arrive for minutes on end.
      if (JSON.stringify(prev[i]) === JSON.stringify(updated)) return prev
      const next = [...prev]
      next[i] = updated
      return next
    })
  }

  // "Confirmed low-value" = 3+ comps agree the resale is under the cutoff.
  // Unenriched lots stay visible — unknown is not the same as confirmed cheap.
  // "Confirmed" low-value = the price is trustworthy AND under the cutoff:
  // either 3+ real comps agree, or the AI identified the item with strong
  // confidence (it knows exactly what it's pricing, even off fewer comps or
  // its own estimate). Weakly-identified lots stay visible — an uncertain
  // cheap guess isn't proof of a cheap item.
  function isConfirmedLowValue(lot) {
    const e = lot.enrichment
    if (e?.est_resale == null || Number(e.est_resale) >= lowValueCutoff) return false
    return e.comp_count >= 3 || e.confidence === 'strong'
  }

  // What's actually in the database for this auction, in plain words.
  function auctionState(a) {
    if (!a.lots_imported) {
      return { text: '', pct: null }
    }
    const pct = Math.round((a.lots_enriched / a.lots_imported) * 100)
    // "X of Y imported" whenever HiBid's catalog size is known — a partial
    // import reads as complete otherwise, and nobody notices the gap.
    const bits = [a.lot_count != null
      ? `${a.lots_imported} of ${a.lot_count} imported`
      : `${a.lots_imported} lots imported`]
    if (a.lots_enriched) bits.push(`${a.lots_enriched} enriched`)
    if (a.lots_inspected) bits.push(`${a.lots_inspected} inspected`)
    if (a.lots_pending) bits.push(`${a.lots_pending} not yet enriched`)
    if (a.lots_failed) bits.push(`${a.lots_failed} failed`)
    return { text: bits.join(' · '), pct }
  }

  function enrichAllLabel(a) {
    const todo = a.lots_unpriced ?? 0
    return todo ? `Price ${todo}` : 'All priced'
  }

  // AI-read shipping estimate, as a compact row tag. Tooltip carries the
  // full policy sentence.
  function shipBadge(a) {
    // The border question comes first: a Canadian house that won't ship
    // into the US makes its fee schedule irrelevant.
    if (a.ships_to_us === false) {
      return { text: 'no US shipping',
               tip: a.ship_summary || 'This house has said it ships within Canada only' }
    }
    const border = a.ships_to_us === true ? ' · ships to US' : ''
    if (a.ship_cost_estimate != null) {
      return { text: `~$${Math.round(a.ship_cost_estimate)}/item ship${border}`, tip: a.ship_summary }
    }
    if (a.ship_summary) {
      const noShip = /pickup only|no shipping/i.test(a.ship_summary)
      return { text: (noShip ? 'no ship' : 'ship: see terms') + border, tip: a.ship_summary }
    }
    if (border) return { text: 'ships to US', tip: a.ship_summary }
    return null
  }

  // Shipping analysis said "no shipping" — worthless unless it's local
  // enough to pick up (source tells us which scan geography found it).
  const isUnshippable = (a) =>
    a.ships_to_us === false
    || (a.ship_summary && a.ship_cost_estimate == null
        && /pickup only|no shipping/i.test(a.ship_summary)
        && a.source !== 'Local Pickup')

  // What the auction actually does, not which scan found it. `source` only
  // records scan geography ("Local Pickup" = inside your radius), so a
  // Houston auction that's actually ship-only was labeled "(Local Pickup)".
  // Once the AI has read the terms, its answer wins.
  const fulfillment = (a) => {
    // The house's own pickup text beats HiBid's Local Pickup tag.
    if (a.ship_only) return 'Ships only'
    if (a.ship_cost_estimate != null) return 'Ships'
    if (a.ship_summary && /pickup only|no shipping/i.test(a.ship_summary)) return 'Pickup only'
    return a.source
  }

  const visibleAuctions = hideUnshippable
    ? auctions.filter((a) => !isUnshippable(a))
    : auctions

  // "Import all" targets: every auction on screen that's still open and —
  // when the scan had a category — isn't already known to have zero
  // matching lots (importing those would just burn time on empty fetches).
  const importAllCandidates = visibleAuctions.filter((a) =>
    !(a.closing_date && parseUtc(a.closing_date) < new Date())
    && !(hasCategoryCount(a) && a.category_lot_count === 0)
    // A house that won't ship into the US: nothing there can be received.
    && a.ships_to_us !== false
    // Only HiBid sales have a catalogue the bulk import can read.
    && !a.external_id)

  async function handleImportAll(boloOnly = false) {
    const ids = importAllCandidates.map((a) => a.id)
    if (!ids.length) return
    const inCategory = scanCategoryId !== -1 && scanCategoryName
    // The two filters compose, so name whichever are actually active
    // rather than pretending there are three fixed choices.
    const what = boloOnly
      ? (inCategory
        ? `only their "${scanCategoryName}" lots that match your BOLO list`
        : 'only lots matching your BOLO list')
      : (inCategory ? `only their "${scanCategoryName}" lots`
                    : 'all their open lots')
    const msg = `Import from all ${ids.length} listed auctions (${what})?\n\n`
      + (boloOnly
        ? `Lots that do not match a BOLO brand are skipped and never `
          + `saved. The matching is free, so this costs the same as a `
          + `full import and simply keeps fewer rows.` + String.fromCharCode(10, 10)
        : '')
      + `Free — no AI calls. Runs in the background: progress shows in the `
      + `bar at the top, and imported lots appear under "My inventory" as each `
      + `auction finishes.`
    if (!await ask(msg, { confirmLabel: 'Import' })) return
    try {
      const r = await importAllAuctions(ids, scanCategoryId, boloOnly)
      notify(`Queued ${r.auctions} auctions for import.`)
    } catch (e) { alertOnce(e.message) }
  }

  // Total lots the keyword actually matches across every listed auction —
  // the number on the "Import N of 'query'" button. Auctions never counted
  // under this exact keyword (a fresh card, or one whose count still
  // belongs to a cleared filter) simply contribute nothing known yet;
  // the import itself still reaches them, since HiBid applies the keyword
  // fresh at fetch time regardless of what the UI could show in advance.
  const matchingImportTotal = importAllCandidates.reduce(
    (sum, a) => sum + (matchCountFor(a, scanCategoryId, scanSearchText) || 0), 0)

  async function handleImportMatching() {
    const ids = importAllCandidates.map((a) => a.id)
    if (!ids.length) return
    const msg = `Import only the lots matching "${scanSearchText}" `
      + `from all ${ids.length} listed auctions`
      + (scanCategoryId !== -1 && scanCategoryName ? ` (within "${scanCategoryName}")` : '')
      + `?\n\nEverything else in each auction stays out. Free — no AI calls. `
      + `Runs in the background: progress shows in the bar at the top, and `
      + `imported lots appear under "My inventory" as each auction finishes.`
    if (!await ask(msg, { confirmLabel: 'Import' })) return
    try {
      const r = await importAllAuctions(ids, scanCategoryId, false, scanSearchText)
      notify(`Queued ${r.auctions} auctions for import.`)
    } catch (e) { alertOnce(e.message) }
  }

  // Watch / unwatch an auction house. Optimistic: the star flips at once and
  // reverts if the call fails, because the only visible effect otherwise is a
  // re-sort that looks like nothing happened.
  const toggleFavorite = useCallback(async (auction) => {
    if (!auction.auctioneer_id) return
    const next = !auction.favorite
    const apply = (fav) => setAuctions((prev) => prev.map((a) =>
      a.auctioneer_id === auction.auctioneer_id ? { ...a, favorite: fav } : a))
    apply(next)
    try {
      if (next) {
        await addFavoriteHouse({ auctionId: auction.id, name: auction.auctioneer })
      } else {
        await removeFavoriteHouse(auction.auctioneer_id)
      }
    } catch (err) {
      apply(!next)
      alertOnce(`Could not ${next ? 'watch' : 'unwatch'} that house: ${err.message}`)
    }
  }, [])

  // Forget an auction. Removed from the list immediately rather than waiting
  // for a refetch — the point of the button is that it goes away. The backend
  // also records the HiBid event id so future scans skip it entirely.
  const hideAuction = useCallback(async (auction) => {
    setAuctions((prev) => prev.filter((a) => a.id !== auction.id))
    setImportedRows((prev) => {
      const next = { ...prev }
      delete next[auction.id]
      return next
    })
    try {
      await setAuctionHidden(auction.id, true)
      setDismissed((prev) => [{ hibid_id: auction.hibid_id, name: auction.name }, ...prev])
    } catch (err) {
      setAuctions((prev) => [...prev, auction])
      alertOnce(`Could not forget that auction: ${err.message}`)
    }
  }, [])

  // Forgotten auctions, for the restore list. Scans skip them, so without
  // this panel there'd be no way back from a mis-click.
  const [dismissedList, setDismissed] = useState([])
  const loadDismissed = useCallback(() => {
    fetchDismissed().then(setDismissed).catch(console.error)
  }, [])
  useEffect(() => { loadDismissed() }, [loadDismissed])

  // Forgetting is permanent and scan-proof, so it asks first — but only when
  // there are imported lots at stake, since the card carries your enrichment
  // work. A plain scan result goes on one click, as before.
  // Auctions ticked for forgetting together - separate from the inventory's
  // selected auctions, so ticking here never changes what the inventory
  // shows. The usage log had "Forget auction" pressed seven times in a row.
  const [forgetPicks, setForgetPicks] = useState(() => new Set())
  const toggleForgetPick = (id) => setForgetPicks((prev) => {
    const next = new Set(prev)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    return next
  })

  async function forgetSelected() {
    const rows = auctionRowsForDisplay.filter((a) => !a.header && forgetPicks.has(a.id))
    if (!rows.length) return
    const withLots = rows.filter((a) => a.lots_imported > 0)
    const lotsKept = withLots.reduce((n, a) => n + a.lots_imported, 0)
    const msg = `Forget ${rows.length} ${rows.length === 1 ? 'auction' : 'auctions'}?\n\n`
      + `${rows.length === 1 ? 'It' : 'They'} won't appear in future scans.`
      + (lotsKept ? ` Your ${lotsKept.toLocaleString()} imported lots from ${withLots.length === 1 ? 'one of them' : `${withLots.length} of them`} stay in My inventory - only the auction cards go away.` : '')
      + `\n\nUndo any of them from "Forgotten" under the scan button.`
    if (!await ask(msg, { confirmLabel: 'Forget them' })) return
    setForgetPicks(new Set())
    await Promise.all(rows.map((a) => hideAuction(a)))
  }

  async function confirmForget(auction) {
    if (auction.lots_imported > 0) {
      const msg = `Forget "${auction.name}"?\n\n`
        + `It won't appear in future scans. Your ${auction.lots_imported} `
        + `imported lots stay in My inventory — only the auction card goes away.\n\n`
        + `Undo it any time from "Forgotten" under the scan button.`
      if (!await ask(msg, { confirmLabel: 'Forget it' })) return
    }
    hideAuction(auction)
  }

  const restoreAuction = useCallback(async (hibidId) => {
    setDismissed((prev) => prev.filter((d) => d.hibid_id !== hibidId))
    try {
      await undismissAuction(hibidId)
    } catch (err) {
      loadDismissed()
      alertOnce(`Could not restore that auction: ${err.message}`)
    }
  }, [loadDismissed])

  // Imported auctions stay pinned at the top from their own accumulated
  // store — a scan replacing the visible list can't knock them off screen.
  // The no-ship filter only applies to discovered auctions; imported ones
  // are yours either way.
  const importedAuctions = Object.values(importedRows)
    .sort((a, b) => (parseUtc(a.closing_date) ?? new Date('9999-01-01')) - (parseUtc(b.closing_date) ?? new Date('9999-01-01')))
  const importedIds = new Set(Object.keys(importedRows).map(Number))
  // The auction picker's own order: most gold first, then by name. Named
  // here rather than sorted inline in the JSX, so "Select all N" ticks
  // exactly the rows the panel is showing and the count cannot drift.
  const pickerRows = Object.values(importedRows)
    .sort((a, b) => ((b.gold_count ?? 0) - (a.gold_count ?? 0)) || a.name.localeCompare(b.name))
  // Search results: nearest first, then soonest-closing. An auction with no
  // drive time yet (not located) goes after every one that has one.
  const byDriveThenClose = (a, b) =>
    ((a.drive_minutes ?? Infinity) - (b.drive_minutes ?? Infinity) || 0)
    || (parseUtc(a.closing_date) ?? new Date('9999-01-01')) - (parseUtc(b.closing_date) ?? new Date('9999-01-01'))
  const notImported = visibleAuctions.filter((a) => !importedIds.has(a.id)).sort(byDriveThenClose)
  // Watched auction houses sit above the rest of the discovered list: a house
  // you've starred is one you already trust, so its sales are worth seeing
  // before a stranger's that happens to close sooner.
  const watchedAuctions = notImported.filter((a) => a.favorite)
  const discoveredAuctions = notImported.filter((a) => !a.favorite)
  // Saved auctions is the imported list on its own, headerless. The search
  // tab shows what the scan found, watched houses first.
  const auctionSections = view === 'saved'
    ? (importedAuctions.length ? [{ key: 'imported', label: null, rows: importedAuctions }] : [])
    : [
      ...(watchedAuctions.length ? [{ key: 'watched', label: `★ Watched houses (${watchedAuctions.length})`, rows: watchedAuctions }] : []),
      ...(discoveredAuctions.length ? [{ key: 'discovered', label: watchedAuctions.length ? `Discovered (${discoveredAuctions.length})` : null, rows: discoveredAuctions }] : []),
    ]
  const listedAuctions = auctionSections.reduce((n, sec) => n + sec.rows.length, 0)
  // A section only collapses when it has a header to click — the lone
  // Discovered section renders headerless, and hiding it would strand the
  // rows with no way to get them back.
  const auctionRowsForDisplay = auctionSections.flatMap((s) => {
    const collapsed = !!s.label && collapsedSections.includes(s.key)
    return [
      ...(s.label ? [{ header: s.label, sectionKey: s.key, collapsed }] : []),
      ...(collapsed ? [] : s.rows),
    ]
  })

  const isClosed = (a) => auctionClosed(a)

  const savedUnpriced = unpricedAcross(importedAuctions, isClosed)

  // Stamp each lot with its auction's name so the table can show/filter it.
  // Memoized: with several thousand lots streamed in, rebuilding this array
  // of copies on every unrelated render is real work on a phone.
  // Closed at the ITEM level: the whole auction ended, or this lot's own
  // HiBid status says it's done — catalogs soft-close progressively, so an
  // open auction can be full of already-closed lots.
  // Closed three ways: the whole auction is over, HiBid says so, or the
  // lot's own closing time has passed (timed sales close lot by lot, and
  // the status only updates on a bid refresh).
  const isClosedItem = (l) =>
    l.auction_closed || /^(closed|sold|ended|passed|archived)/i.test(l.status || '')
    || (l.closes_at && parseUtc(l.closes_at) < new Date())

  // Lots the user just enriched or inspected are exempt from the hide rules
  // for a while - a fresh result that instantly trips a filter vanishes
  // before it can be read. (A manual hide still wins.) Named, because the
  // over-max stage below has to honour the same exemption.
  const isJustTouched = (l) =>
    !!touchedRef.current[l.lot_id] &&
    Date.now() - touchedRef.current[l.lot_id] < 15 * 60 * 1000

  // Auctions past the drive limit. Ship-only sales are left out: a far
  // auction that ships is not a drive at all, and hiding it would hide
  // lots that can still be had by mail.
  // Auctions holding an open gold mine: never too far to drive to.
  const goldAuctionIds = useMemo(() => new Set(lots
    .filter((l) => l.enrichment?.roi_status === 'GOLD MINE' && !isClosedItem(l))
    .map((l) => l.auction_id)), [lots])  // eslint-disable-line react-hooks/exhaustive-deps
  const allAuctionRows = useMemo(
    () => Object.values({ ...Object.fromEntries(auctions.map((a) => [a.id, a])), ...importedRows }),
    [auctions, importedRows])
  const tooFarIds = useMemo(() => {
    if (!hideFar || !driveFrom) return new Set()
    return farAuctionIds(allAuctionRows, maxDriveMinutes, goldAuctionIds)
  }, [hideFar, driveFrom, allAuctionRows, maxDriveMinutes, goldAuctionIds])
  const farKeptForGold = hideFar && driveFrom
    ? keptForGold(allAuctionRows, maxDriveMinutes, goldAuctionIds) : 0

  // Staged, so each box can say how many IT removes. Counting against the
  // whole inventory instead was misleading: the over-max box read 4,574
  // while only 1,385 of those were still on screen for it to remove - the
  // rest had already gone to "hide closed" and "hide low value". A box must
  // also not be counted against a list its own filter has already emptied,
  // or it reads (0) exactly when it is doing something - which is why the
  // two kind-of-thing hides below come after this stage, not inside it.
  const lotsBeforeKinds = useMemo(() => {
    const auctionNames = { ...auctionIndex, ...Object.fromEntries(auctions.map((a) => [a.id, a.name])) }
    return lots
      .filter((l) => {
        if (!showHiddenLots && l.hidden) return false
        // A pickup-only lot in an auction outside the scan radius: HiBid
        // says it doesn't ship, and it's too far to collect. Never shown.
        if (l.unreachable_pickup) return false
        if (!closesWithin(l, closingHours, Date.now(), parseUtc)) return false
        if (isJustTouched(l)) return true
        if (hideLowValue && isConfirmedLowValue(l)) return false
        if (hideHardShip && l.logistics_ease === 'HARD') return false
        if (hideNoUsShip && l.auction_no_us_ship) return false
        if (hideClosed && isClosedItem(l)) return false
        if (tooFarIds.has(l.auction_id)) return false
        // A lot whose title never says how many pieces it holds has no
        // per-item price, so it can never satisfy this box.
        if (cheapMediaOnly && !(l.media_per_item != null
                                && l.media_per_item < Number(maxPerItem))) return false
        return true
      })
      .map((l) => ({ ...l,
                     auction_name: l.auction_name ?? auctionNames[l.auction_id] ?? '—',
                     item_closed: isClosedItem(l) }))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [lots, auctions, auctionIndex, showHiddenLots, hideLowValue, lowValueCutoff, hideHardShip, hideNoUsShip, hideClosed, cheapMediaOnly, maxPerItem, tooFarIds, closingHours])
  // What each of these two boxes removes from what the other boxes leave -
  // counted before either of them runs, so the number holds whether the box
  // is ticked or not. Counted independently of each other: a lot that is
  // both a power tool and on the never list counts in both.
  // How many bulk media lots clear the bar, counted before the box runs so
  // the number is there to decide by rather than only after ticking.
  const cheapMediaCount = useMemo(
    () => lots.reduce((n, l) => n + (l.media_per_item != null
      && l.media_per_item < Number(maxPerItem) ? 1 : 0), 0),
    [lots, maxPerItem])
  const poweredCount = useMemo(
    () => lotsBeforeKinds.reduce(
      (n, l) => n + (!isJustTouched(l) && l.powered_tool ? 1 : 0), 0),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [lotsBeforeKinds])
  const neverCount = useMemo(
    () => lotsBeforeKinds.reduce(
      (n, l) => n + (!isJustTouched(l) && l.never_label ? 1 : 0), 0),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [lotsBeforeKinds])
  const overBidCount = useMemo(
    () => lotsBeforeKinds.reduce(
      (n, l) => n + (!isJustTouched(l) && isOverBidLimit(l, maxBidLimit) ? 1 : 0), 0),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [lotsBeforeKinds, maxBidLimit])
  // Now apply them. A just-touched lot is exempt here as it is above: a
  // result that vanishes the moment it arrives cannot be read.
  const lotsBeforeOverMax = useMemo(
    () => lotsBeforeKinds.filter((l) => {
      if (isJustTouched(l)) return true
      if (hidePowered && l.powered_tool) return false
      if (hideNever && l.never_label) return false
      if (hideOverBid && isOverBidLimit(l, maxBidLimit)) return false
      return true
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [lotsBeforeKinds, hidePowered, hideNever, hideOverBid, maxBidLimit])
  // What the over-max box would remove from what is otherwise on screen -
  // which is what its number should say. Exempt lots are not counted,
  // because they are not removed either.
  const overMaxCount = useMemo(
    () => lotsBeforeOverMax.reduce(
      (n, l) => n + (!isJustTouched(l) && isOverMaxBid(l) ? 1 : 0), 0),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [lotsBeforeOverMax])
  const lotsBeforeGold = useMemo(
    () => (hideOverMax
      ? lotsBeforeOverMax.filter((l) => isJustTouched(l) || !isOverMaxBid(l))
      : lotsBeforeOverMax),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [lotsBeforeOverMax, hideOverMax])
  const goldCount = useMemo(
    () => lotsBeforeGold.reduce((n, l) => n + (isGoldMine(l) ? 1 : 0), 0),
    [lotsBeforeGold])
  const visibleLots = useMemo(
    () => (goldOnly ? lotsBeforeGold.filter(isGoldMine) : lotsBeforeGold),
    [lotsBeforeGold, goldOnly])
  const hiddenCount = lots.length - lotsBeforeGold.length
  // Loaded lots per auction, before any filter - so each auction's header
  // can say how many of its lots the filters are keeping out of view.
  const loadedByAuction = useMemo(() => {
    const n = {}
    for (const l of lots) n[l.auction_id] = (n[l.auction_id] || 0) + 1
    return n
  }, [lots])
  // The filters you've changed from this view's defaults, each named, each
  // with a switch back. The usage log had the Filters panel opened 16 times
  // in two weeks against 9 changes made in it - opened to read what was set,
  // not to change it. Defaults get no chip: they're the normal state, and
  // seven chips for it would be noise.
  const defaultOf = (name) => VIEW_FILTER_DEFAULTS[filterView]?.[name] ?? FILTER_DEFAULTS[name]
  const changedRule = (key, value, set, hiding, showing) => (
    value !== defaultOf(key) && { name: value ? hiding : showing, off: () => set(defaultOf(key)) })
  const activeRules = [
    changedRule('hideLowValue', hideLowValue, setHideLowValue,
                `Hiding under $${lowValueCutoff}`, 'Showing low-value'),
    changedRule('hideOverMax', hideOverMax, setHideOverMax, 'Hiding over max bid', 'Showing over max bid'),
    changedRule('hideOverBid', hideOverBid, setHideOverBid,
                `Hiding bids over $${maxBidLimit}`, `Showing bids over $${maxBidLimit}`),
    changedRule('hidePowered', hidePowered, setHidePowered, 'Hiding power tools', 'Showing power tools'),
    changedRule('hideNever', hideNever, setHideNever, 'Hiding never-buy', 'Showing never-buy'),
    changedRule('hideHardShip', hideHardShip, setHideHardShip, 'Hiding hard to ship', 'Showing hard to ship'),
    changedRule('hideNoUsShip', hideNoUsShip, setHideNoUsShip, 'Hiding no US shipping', 'Showing no US shipping'),
    changedRule('hideClosed', hideClosed, setHideClosed, 'Hiding closed', 'Showing closed'),
    !!driveFrom && changedRule('hideFar', hideFar, setHideFar,
                               `Hiding over ${maxDriveMinutes} min away`, 'Showing far auctions'),
    changedRule('cheapMediaOnly', cheapMediaOnly, setCheapMediaOnly, `Media under $${maxPerItem} only`, ''),
    filters.flaggedOnly && { name: 'Flagged only', off: () => setFilters((f) => ({ ...f, flaggedOnly: false })) },
    // On a phone the dropdown is behind Filters, so say when it's on.
    isMobile && closingHours > 0 && {
      name: `Closes ${CLOSING_WINDOWS.find((w) => w.hours === closingHours)?.label}`,
      off: () => setClosingHours(0) },
    categoryFilter && { name: categoryFilter, off: () => setCategoryFilter('') },
  ].filter(Boolean)


  // The Inventory controls. The table renders them in its one toolbar row
  // (search, view, scope, lenses, actions - as the design lays it out);
  // with no lots to show there is no table, so the section above it
  // renders them instead and a filter that empties the list stays reachable.
  const invScope = (<>
          <details className="picker" style={{ position: 'relative', maxWidth: isMobile ? '100%' : 440 }}>
            <summary title="Tick one or more imported auctions to see just their items">
              {selectedAuctions.length
                ? `${selectedAuctions.length} auction${selectedAuctions.length === 1 ? '' : 's'} selected ▾`
                : `All ${Object.keys(importedRows).length} auctions ▾`}
            </summary>
            <div className="panel">
              {/* Ticking them one at a time was the longest unbroken run in
                  the usage log - 19 checkboxes without another action
                  between them. Selecting every auction is NOT the same as
                  selecting none: the per-auction buttons beside this panel,
                  "Import N missing" among them, only appear for auctions
                  that are ticked. */}
              <div style={{ display: 'flex', gap: 4, marginBottom: 4 }}>
                <button onClick={() => setSelectedAuctions(pickerRows.map((a) => a.id))}
                        disabled={selectedAuctions.length === pickerRows.length
                                  || !pickerRows.length}
                        data-track="Select all auctions"
                        title="Tick every imported auction — the per-auction buttons, including any unfinished imports, then show up for all of them"
                        style={{ flex: 1, padding: 6, fontSize: 13 }}>
                  Select all {pickerRows.length}
                </button>
                <button onClick={() => setSelectedAuctions([])}
                        disabled={!selectedAuctions.length}
                        data-track="Show all auctions (clear selection)"
                        title="Untick everything and go back to items from every auction"
                        style={{ flex: 1, padding: 6, fontSize: 13 }}>
                  Show all auctions
                </button>
              </div>
              {pickerRows
                .map((a) => (
                  <label key={a.id}
                         style={{ display: 'flex', gap: 6, alignItems: 'flex-start',
                                  padding: '6px 4px', fontSize: 13, cursor: 'pointer' }}>
                    <input
                      type="checkbox"
                      checked={selectedAuctions.includes(a.id)}
                      onChange={() => toggleAuctionSelected(a.id)}
                      style={{ marginTop: 2 }}
                      data-track="Select this auction"
                    />
                    <span style={{ lineHeight: 1.3 }}>
                      {a.name}
                      <div style={{ color: 'var(--muted)', fontSize: 12 }}>
                        {[a.city, a.state].filter(Boolean).join(', ') || '—'}
                        {a.drive_minutes != null ? ` · ${formatDrive(a.drive_minutes)}` : ''}
                        {a.lot_count != null ? ` · ${a.lots_imported} of ${a.lot_count} imported` : ''}
                        {a.gold_count ? ` · ${a.gold_count} gold` : ''}
                      </div>
                    </span>
                  </label>
                ))}
            </div>
          </details>
  </>)
  const invImportMissing = (<>
          {/* A selected auction with fewer lots in the DB than on HiBid gets
              a one-click "finish the import" — the usual arrival here is the
              View button or a lot's auction tag, where the gap is invisible. */}
          {selectedAuctions
            .map((id) => importedRows[id])
            .filter((a) => missingLots(a) > 0)
            .map((a) => (
              <button key={`partial-${a.id}`}
                      data-track="Import N missing"
                      onClick={() => handleImport(a.id, -1, '', { stay: true })}
                      title={`${missingLots(a).toLocaleString()} open lots of "${a.name}" aren't imported yet - import them (free, no AI calls)`}
                      style={{ padding: 8, fontSize: 14 }}>
                Import {missingLots(a).toLocaleString()} missing
                {selectedAuctions.length > 1 ? ` · ${a.name.length > 22 ? `${a.name.slice(0, 22)}…` : a.name}` : ''}
              </button>
            ))}
  </>)
  const invActions = (<>
          {/* The app-wide actions, behind one door: the one green button on
              the page is the table's own "Price N unpriced lots", which prices
              exactly what the filters show. These reach past the filters. */}
          <details className="picker" style={{ position: 'relative', marginLeft: isMobile ? 0 : 'auto' }}>
            <summary aria-label="More actions" data-track="More actions">
              {isMobile ? <span aria-hidden="true" className="more-dots">⋯</span> : 'More actions ▾'}
            </summary>
            <div className="panel" style={{ display: 'flex', flexDirection: 'column', gap: 6,
                                            left: isMobile ? 0 : 'auto', right: isMobile ? 'auto' : 0 }}
                 onClick={(ev) => { if (ev.target.closest('button')) ev.currentTarget.closest('details').open = false }}>
            <button style={{ textAlign: 'left' }}
                    onClick={runBusy('bid-refresh', 'Starting the bid refresh…', handleRefreshBids)}
                    disabled={!!busy['bid-refresh']}
                    title="Re-pull current bids from HiBid for your open gold mines and recompute their max bids. Free — progress shows in the top bar. To refresh other lots, select them and use Refresh bids there.">
              Refresh bids
            </button>
            {(<>
            <button style={{ textAlign: 'left' }}
                    onClick={runBusy('comps-all', 'Counting unpriced items…', handleCompsOnly)}
                    disabled={!!busy['comps-all']}
                    title="The default way to price: for every unpriced item in view (the ticked auctions and the category dropdown), look up sold comps on its auction title as-is. No AI cost - about one SoldComps request per title. Asks first only over 500 items">
              {categoryFilter ? `Price all in ${categoryFilter} with comps (no AI)` : 'Price all with comps (no AI)'}
            </button>
            <button style={{ textAlign: 'left' }}
                    onClick={runBusy('inspect-no-value', 'Counting items with no value…', handleInspectNoValue)}
                    disabled={!!busy['inspect-no-value']}
                    title="For the items comps couldn't price: AI reads each photo, identifies what is in it and prices it. Asks first only over $1">
              AI-price what comps missed
            </button>
            {/* Used 21 times in two weeks, so it lives with the other
                actions rather than inside Filters - last in the menu and
                set apart, because it deletes. */}
            <button className="danger" style={{ textAlign: 'left', marginTop: 6 }}
                    onClick={runBusy('flush', 'Counting closed items…', handleFlushClosed)}
                    disabled={!!busy.flush}
                    title="Permanently delete all items whose auction has closed (asks first)">
              Flush closed items
            </button>
            </>)}
            </div>
          </details>
  </>)
  // Split so the phone can place them apart: the Filters button beside
  // the search, the rest behind it.
  const invGold = (<>
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, whiteSpace: 'nowrap' }}>
            {/* data-track names this explicitly because the visible label
                carries a count, and the tracker reads the label text. */}
            <input
              type="checkbox"
              checked={goldOnly}
              onChange={(ev) => setGoldOnly(ev.target.checked)}
              data-track="Gold mines only"
            /> Gold mines only
            <span style={{ color: 'var(--muted)' }}>
              ({goldCount.toLocaleString()} of {lotsBeforeGold.length.toLocaleString()})
            </span>
          </label>
  </>)
  const invFiltersButton = (<>
          <button onClick={() => setFiltersOpen((v) => !v)}
                  aria-expanded={filtersOpen}
                  data-track="Filters panel"
                  title="Every hide rule, the gold-mine ROI target, the never list, and clean-up"
                  style={{ fontSize: 13, padding: '4px 10px' }}>
            Filters
            {hiddenCount > 0 && <span className="filters-hidden" style={{ color: 'var(--muted)', fontWeight: 400 }}> · {hiddenCount.toLocaleString()} hidden</span>}
            {' '}{filtersOpen ? '▴' : '▾'}
          </button>
          {!filtersOpen && activeRules.length > 0 && (
            <span className="filter-chips" aria-label="Filters on">
              {activeRules.map((r) => (
                <span key={r.name} className="filter-chip">
                  {r.name}
                  <button type="button" onClick={r.off}
                          aria-label={`Undo: ${r.name}`}
                          title={`Back to the default: ${r.name}`}
                          data-track="Filter chip off">×</button>
                </span>
              ))}
            </span>
          )}
  </>)
  const invHidden = (<>
          {hiddenCount > 0 && (
            <span style={{ color: 'var(--muted)', whiteSpace: 'nowrap' }}
                  title="Items the rules under More filters are keeping out of view">
              {hiddenCount.toLocaleString()} hidden
            </span>
          )}
  </>)
  // Inventory only: Live is already one auction, in closing order.
  const invClosing = view === 'items' && (
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 6, whiteSpace: 'nowrap' }}
                 title="Show only items that close within this long from now">
            Closes
            <select value={closingHours}
                    onChange={(ev) => setClosingHours(Number(ev.target.value))}
                    data-track="Closes within"
                    style={{ padding: '4px 6px', fontSize: 13 }}>
              <option value={0}>any time</option>
              {CLOSING_WINDOWS.map((w) => <option key={w.hours} value={w.hours}>{w.label}</option>)}
            </select>
          </label>
  )
  const invLenses = (<>{invGold}{invClosing}{invFiltersButton}</>)
  const invPanel = (<>
        {filtersOpen && (
          <div style={{ marginTop: 8, padding: 12, borderRadius: 8,
                        border: '1px solid var(--border, #555)',
                        display: 'grid', gap: 14, fontSize: 13,
                        gridTemplateColumns: isMobile ? '1fr' : 'repeat(auto-fit, minmax(240px, 1fr))' }}>

            <fieldset style={panelGroup}>
              <legend style={panelLegend}>Hide from view</legend>
              <label style={panelRow}
                     title="Hide items priced under the cutoff when the value is trustworthy — 3+ comps agree, or the AI identified the item with strong confidence">
                <input
                  type="checkbox"
                  checked={hideLowValue}
                  onChange={(ev) => setHideLowValue(ev.target.checked)}
                /> Hide low-value (&lt; $
                <NumberField
                  value={lowValueCutoff}
                  onCommit={setLowValueCutoff}
                  aria-label="Low-value cutoff, dollars"
                  style={{ width: 44 }}
                />)
              </label>
              <label style={panelRow}
                     title="The bid has passed what this lot could be resold for, after fees and shipping - the red ROI. Only lots priced from sold comps, a retail price or an audit of those are hidden, never one priced by guess.">
                <input
                  type="checkbox"
                  checked={hideOverMax}
                  onChange={(ev) => setHideOverMax(ev.target.checked)}
                  data-track="Hide over max bid"
                /> Hide over max bid
                <span style={{ color: 'var(--muted)' }}>({overMaxCount.toLocaleString()})</span>
              </label>
              <label style={panelRow}
                     title="The most you will bid on anything, whatever it could resell for. A lot whose next bid is over this is hidden.">
                <input
                  type="checkbox"
                  checked={hideOverBid}
                  onChange={(ev) => setHideOverBid(ev.target.checked)}
                  data-track="Hide bids over my limit"
                /> Hide bids over $
                <NumberField
                  value={maxBidLimit}
                  onCommit={setMaxBidLimit}
                  min={1}
                  aria-label="Highest bid to show, dollars"
                  style={{ width: 62 }}
                />
                <span style={{ color: 'var(--muted)' }}>({overBidCount.toLocaleString()})</span>
              </label>
              <label style={panelRow}
                     title="Saws, sanders, compressors, mowers and the like - anything whose worth depends on a motor running, which a photo cannot show and you cannot test before bidding. Hand tools are not affected.">
                <input
                  type="checkbox"
                  checked={hidePowered}
                  onChange={(ev) => setHidePowered(ev.target.checked)}
                  data-track="Hide power tools"
                /> Hide power tools
                <span style={{ color: 'var(--muted)' }}>({poweredCount.toLocaleString()})</span>
              </label>
              <span style={panelRow}>
                <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
                       title="Kinds of thing you never want to see at all - the opposite of the BOLO list">
                  <input
                    type="checkbox"
                    checked={hideNever}
                    onChange={(ev) => setHideNever(ev.target.checked)}
                    data-track="Hide never list"
                  /> Hide never-buy
                  <span style={{ color: 'var(--muted)' }}>({neverCount.toLocaleString()})</span>
                </label>
                <button onClick={() => setNeverOpen((v) => !v)}
                        aria-expanded={neverOpen}
                        data-track="Edit never list"
                        style={{ fontSize: 12, padding: '1px 6px' }}>
                  {neverOpen ? 'Done' : 'Edit list'}
                </button>
              </span>
              <label style={panelRow}>
                <input
                  type="checkbox"
                  checked={hideHardShip}
                  onChange={(ev) => setHideHardShip(ev.target.checked)}
                /> Hide HARD ship
              </label>
              <label style={panelRow}
                     title="Lots from a Canadian house that has said it won't ship into the US — winnable, never receivable">
                <input
                  type="checkbox"
                  checked={hideNoUsShip}
                  onChange={(ev) => setHideNoUsShip(ev.target.checked)}
                /> Hide no US shipping
              </label>
              <label style={panelRow}>
                <input
                  type="checkbox"
                  checked={hideClosed}
                  onChange={(ev) => setHideClosed(ev.target.checked)}
                /> Hide closed
              </label>
              <label style={{ ...panelRow, opacity: driveFrom ? 1 : 0.6 }}
                     title={driveFrom
                       ? `Pickup auctions more than this many minutes' drive from ${driveFrom.label || driveFrom.address}, one way. Never hidden: an auction with an open gold mine (worth the drive), one that ships, or one with no drive time yet.`
                       : 'Set your address first: Inventory, By auction view, "Set your address".'}>
                <input
                  type="checkbox"
                  checked={hideFar}
                  disabled={!driveFrom}
                  onChange={(ev) => setHideFar(ev.target.checked)}
                  data-track="Hide far auctions"
                /> Hide auctions more than
                <input
                  type="number"
                  min="5"
                  step="5"
                  value={maxDriveMinutes}
                  disabled={!driveFrom}
                  aria-label="Longest drive to show, in minutes"
                  onChange={(ev) => setMaxDriveMinutes(Number(ev.target.value) || 0)}
                  style={{ width: 48 }}
                /> min away
                <span style={{ color: 'var(--muted)' }}>
                  {driveFrom
                    ? `(${tooFarIds.size} ${tooFarIds.size === 1 ? 'auction' : 'auctions'}${farKeptForGold ? `; ${farKeptForGold} kept for ${farKeptForGold === 1 ? 'its gold mine' : 'their gold mines'}` : ''})`
                    : '(set your address first)'}
                </span>
              </label>
            </fieldset>

            <fieldset style={panelGroup}>
              <legend style={panelLegend}>Only show</legend>
              <label style={{ ...panelRow, flexDirection: 'column', alignItems: 'stretch', gap: 4 }}>
                Category
                <select
            value={categoryFilter}
            onChange={(ev) => setCategoryFilter(ev.target.value)}
            title="Show only items in one HiBid category — across every auction, or just the selected ones"
            style={{ padding: 6, fontSize: 13, maxWidth: '100%' }}
          >
            <option value="">All categories</option>
            {lotCategories.map((c) => (
              <option key={c.category} value={c.category}>{c.category} ({c.lots})</option>
            ))}
          </select>
              </label>
              <label style={panelRow}>
                <input
                  type="checkbox"
                  checked={filters.boloOnly}
                  onChange={(ev) => setFilters((f) => ({ ...f, boloOnly: ev.target.checked }))}
                /> BOLO only
              </label>
              <label style={panelRow}
                     title="Lots you've flagged as having wrong comps — a worklist for fixing the algorithm">
                <input
                  type="checkbox"
                  checked={filters.flaggedOnly}
                  onChange={(ev) => setFilters((f) => ({ ...f, flaggedOnly: ev.target.checked }))}
                /> Flagged only
              </label>
              <label style={panelRow}
                     title="Bulk media lots - CDs, DVDs, VHS, records, books - priced by the piece. The count is read from the seller's own title, so a lot that never says how many is not shown here at all.">
                <input
                  type="checkbox"
                  checked={cheapMediaOnly}
                  onChange={(ev) => setCheapMediaOnly(ev.target.checked)}
                  data-track="Cheap media lots only"
                /> Media under $
                <input type="number" min="0" step="0.05" value={maxPerItem}
                       onChange={(ev) => setMaxPerItem(ev.target.value)}
                       title="Highest average price per disc, tape or book"
                       style={{ width: 58 }} />
                <span style={{ color: 'var(--muted)' }}>/item ({cheapMediaCount.toLocaleString()})</span>
              </label>
              <label style={panelRow}
                     title="Lots you hid with the hide button — check to see and unhide them">
                <input
                  type="checkbox"
                  checked={showHiddenLots}
                  onChange={(ev) => setShowHiddenLots(ev.target.checked)}
                  data-track="Show hidden lots"
                /> Show hidden ({lots.filter((l) => l.hidden).length})
              </label>
            </fieldset>

            <fieldset style={panelGroup}>
              <legend style={panelLegend}>Gold mine rules</legend>
              <span style={panelRow}
                    title="An item is a GOLD MINE when its current bid still clears this return after all fees. Saving re-grades every item for free.">
                at
                <input
                  type="number"
                  value={targetRoi}
                  onChange={(ev) => setTargetRoi(ev.target.value)}
                  style={{ width: 58 }}
                />% ROI
                <button style={{ fontSize: 12, padding: '3px 9px' }} onClick={handleSaveRoi} data-track="Save ROI target">Save target</button>
              </span>
              <span style={panelRow}
                    title="Everything you sell ships in this poly mailer. A lot that won't fit it is never a gold mine. Saving re-grades every item for free.">
                fits a
                <input type="number" min="2" step="0.5" value={mailerW}
                       onChange={(ev) => setMailerW(ev.target.value)}
                       aria-label="Mailer width, inches" style={{ width: 52 }} />
                x
                <input type="number" min="2" step="0.5" value={mailerL}
                       onChange={(ev) => setMailerL(ev.target.value)}
                       aria-label="Mailer length, inches" style={{ width: 52 }} />
                in mailer
                <button style={{ fontSize: 12, padding: '3px 9px' }} onClick={handleSaveMailer} data-track="Save mailer size">Save size</button>
              </span>
              {goldRules && (<>
                <label style={panelRow}
                       title="A lot that won't fit the mailer above is never a gold mine, and bulk pricing skips it.">
                  <input type="checkbox" checked={goldRules.mailer}
                         onChange={(ev) => setRule('mailer', ev.target.checked)} />
                  Must fit the mailer
                </label>
                <label style={panelRow}
                       title="Judged on the AI's weight when it has one, else a rough estimate from the item type.">
                  <input type="checkbox" checked={goldRules.weight}
                         onChange={(ev) => setRule('weight', ev.target.checked)} />
                  Weighs at most
                  <input type="number" min="0.1" step="1" value={goldRules.max_weight_lb}
                         disabled={!goldRules.weight}
                         onChange={(ev) => setRule('max_weight_lb', ev.target.value)}
                         aria-label="Heaviest gold mine, pounds" style={{ width: 52 }} />
                  lb
                </label>
                <label style={panelRow}
                       title="The max bid stops where your profit would drop below this.">
                  <input type="checkbox" checked={goldRules.min_profit}
                         onChange={(ev) => setRule('min_profit', ev.target.checked)} />
                  Clears at least $
                  <input type="number" min="0" step="1" value={goldRules.min_profit_usd}
                         disabled={!goldRules.min_profit}
                         onChange={(ev) => setRule('min_profit_usd', ev.target.value)}
                         aria-label="Least profit for a gold mine, dollars" style={{ width: 52 }} />
                  profit
                </label>
                <label style={panelRow}
                       title="A printed retail price, an audit or a melt value counts as the second source.">
                  <input type="checkbox" checked={goldRules.two_comps}
                         onChange={(ev) => setRule('two_comps', ev.target.checked)} />
                  Backed by 2+ agreeing comps
                </label>
                <label style={panelRow}
                       title="Rolex, Omega, Cartier and similar are never gold mines, however low the bid is so far, and bulk pricing skips them. Boxes, links and manuals still count.">
                  <input type="checkbox" checked={goldRules.no_luxury_watches ?? true}
                         onChange={(ev) => setRule('no_luxury_watches', ev.target.checked)} />
                  No luxury watches
                </label>
                <span style={panelRow}>
                  <button style={{ fontSize: 12, padding: '3px 9px' }} onClick={handleSaveGoldRules}
                          data-track="Save gold mine rules">Save rules</button>
                </span>
              </>)}
            </fieldset>
          </div>
        )}
        {neverOpen && (
          <NeverListEditor rules={neverRules} onChanged={onNeverChanged} />
        )}
  </>)

  // The views of the open tab. On a phone, a row of pills under the tabs;
  // on desktop they sit in the header row beside the tabs, as the design
  // has them, which gives the page back a whole row.
  const viewSwitch = (TABS.find((t) => t.views.includes(view)) ?? TABS[0]).views.length > 1 && (
      <div className={isMobile ? 'views-inline views-phone' : 'views-inline'}>
        {(TABS.find((t) => t.views.includes(view)) ?? TABS[0]).views.map((v) => (
          <button
            key={v}
            aria-current={view === v ? 'page' : undefined}
            className={`subtab${view === v ? ' active' : ''}`}
            onClick={() => setView(v)}
          >
            {isMobile ? {
              auctions: 'Search',
              saved: `Imported ${importedAuctions.length}`,
              items: `Inventory ${(tabCounts.items ?? lotTotal).toLocaleString()}`,
              live: liveIds.length ? `● Live ${liveIds.length}` : 'Live',
              queue: queueN ? `Queue ${queueN.toLocaleString()}` : 'Queue',
            }[v] : {
              auctions: 'Search Auctions',
              saved: `Imported Auctions (${importedAuctions.length})`,
              items: `My Inventory (${(tabCounts.items ?? lotTotal).toLocaleString()})`,
              live: liveIds.length ? `● Live (${liveIds.length})` : 'Live',
              queue: queueN ? `Queue (${queueN.toLocaleString()})` : 'Queue',
            }[v]}
          </button>
        ))}
      </div>
  )

  return (
    <div>
      <StatusBar onQuiet={refreshAll} onStatus={onStatus} />
      <Notice />
      <ConfirmDialog />
      <main style={{ padding: isMobile ? '0.75rem' : '1.5rem 2rem',
                    maxWidth: 1500, margin: '0 auto' }}>
      {/* On a phone the wordmark and the three sections share one row: two
          stacked rows pushed the first lot most of the way down the screen. */}
      <div style={isMobile
        ? { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8,
            borderBottom: '1px solid var(--border)' }
        : { display: 'flex', alignItems: 'flex-end', gap: 28,
            borderBottom: '1px solid var(--border)' }}>
      <h1 className="wordmark"
          style={{ fontSize: isMobile ? 17 : 28, margin: isMobile ? 0 : '0 0 8px',
                   display: 'flex', alignItems: 'baseline', gap: 10 }}>
        AuctionScout
      </h1>

      <nav aria-label="Sections" style={{ display: 'flex', flexWrap: 'nowrap', gap: isMobile ? 0 : 4 }}>
        {TABS.map((t) => (
          <button
            key={t.key}
            aria-current={t.views.includes(view) ? 'page' : undefined}
            className={`tab${t.views.includes(view) ? ' active' : ''}`}
            onClick={() => setView(lastViewIn.current[t.key])}
            style={isMobile ? { fontSize: 14, padding: '10px 6px' } : undefined}
          >
            {t.key === 'queue' && queueN ? `Queue (${queueN.toLocaleString()})` : t.label}
          </button>
        ))}
      </nav>
      {!isMobile && viewSwitch}
      </div>
      {/* Every in-flight action shows here — several can run at once, since
          starting one no longer blocks another. */}
      {Object.keys(busy).length > 0 && (
        <div style={{ fontSize: 13, color: 'var(--muted)', margin: '8px 0 0',
                      display: 'flex', flexDirection: 'column', gap: 2 }}>
          {Object.entries(busy).map(([key, label]) => (
            <span key={key}><span className="spinner" /> {label}</span>
          ))}
        </div>
      )}
      {isMobile && viewSwitch}

      {(view === 'auctions' || view === 'saved') && (
      <section style={{ marginBottom: '1.5rem' }}>
        {/* Form wrapper: pressing Enter in any filter field runs the scan */}
        {view === 'auctions' && (
        <form onSubmit={(ev) => { ev.preventDefault(); handleScan() }}
              style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
        {/* Row 1: what to look for */}
        <input
          value={scan.search_text}
          onChange={(ev) => setScanField('search_text', ev.target.value)}
          placeholder="Keyword (auction name/content)…"
          aria-label="Keyword"
          style={{ padding: 8, fontSize: 14, width: '100%', maxWidth: isMobile ? '100%' : 480,
                   boxSizing: 'border-box' }}
        />
        {/* Row 2: narrowing filters, evenly gapped */}
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
          <select aria-label="Category" value={scan.category_id} onChange={(ev) => setScanField('category_id', ev.target.value)}
                  style={{ flex: isMobile ? '1 1 45%' : '0 1 auto', padding: 6, fontSize: 14, minWidth: 140 }}>
            <option value={-1}>All categories</option>
            {categories.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
          </select>
          <select aria-label="Auction type" value={scan.auction_type} onChange={(ev) => setScanField('auction_type', ev.target.value)}
                  style={{ flex: isMobile ? '1 1 45%' : '0 1 auto', padding: 6, fontSize: 14, minWidth: 130 }}>
            <option value="ALL">All auction types</option>
            <option value="ONLINE">Online Only</option>
            <option value="WEBCAST">Live Webcast</option>
            <option value="ABSENTEE">Absentee</option>
            <option value="LISTING">Listing Only</option>
          </select>
          <select aria-label="Auction status" value={scanIsAnywhere ? 'CLOSING' : scan.status}
                  onChange={(ev) => setScanField('status', ev.target.value)}
                  disabled={scanIsAnywhere}
                  title={scanIsAnywhere ? 'Anywhere is locked to "Closing soon" so it can\'t return every auction on HiBid' : undefined}
                  style={{ flex: isMobile ? '1 1 45%' : '0 1 auto', padding: 6, fontSize: 14, minWidth: 110 }}>
            <option value="OPEN">Open</option>
            <option value="CLOSING">Closing soon</option>
            <option value="HOT">Hot</option>
            <option value="ALL">Any status</option>
          </select>
          <input
            value={scan.zip}
            onChange={(ev) => setScanField('zip', ev.target.value)}
            placeholder="Zip, e.g. 77058…"
            aria-label="Zip code"
            name="zip" inputMode="numeric" autoComplete="postal-code"
            style={{ flex: isMobile ? '1 1 45%' : '0 1 auto', padding: 6, fontSize: 14,
                     minWidth: 90, maxWidth: 130, boxSizing: 'border-box' }}
          />
          <select aria-label="Radius" value={scan.radius_miles} onChange={(ev) => setScanField('radius_miles', ev.target.value)}
                  style={{ flex: isMobile ? '1 1 45%' : '0 1 auto', padding: 6, fontSize: 14, minWidth: 100 }}>
            <option value={5}>5 miles</option>
            <option value={25}>25 miles</option>
            <option value={50}>50 miles</option>
            <option value={100}>100 miles</option>
            <option value={250}>250 miles</option>
            <option value={500}>500 miles</option>
            <option value={-1}>Anywhere</option>
          </select>
        </div>
        {/* Row 3: go + the results-shaping toggle */}
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12 }}>
          <button type="submit" disabled={!!busy['scan-hibid']} className="primary"
                  style={isMobile ? { flex: '1 1 100%', padding: 10, fontSize: 15 }
                                  : { padding: '8px 18px' }}>
            {busy['scan-hibid'] ? <><span className="spinner" />Scanning…</> : 'Scan auctions'}
          </button>
          {importAllCandidates.length > 1 && (
            <button type="button" onClick={handleImportAll}
                    data-track="Import all"
                    title={scanCategoryId !== -1 && scanCategoryName
                      ? `Import the matching "${scanCategoryName}" lots from every open auction listed below — one background job`
                      : 'Import all open lots from every auction listed below — one background job'}
                    style={isMobile ? { flex: '1 1 100%', padding: 10, fontSize: 15 }
                                    : { padding: '8px 18px' }}>
              Import all ({importAllCandidates.length}
              {scanCategoryId !== -1 && scanCategoryName ? ` · ${scanCategoryName}` : ''})
            </button>
          )}
          {scanSearchText && matchingImportTotal > 0 && (
            <button type="button" onClick={handleImportMatching}
                    data-track="Import matching lots"
                    title={`Import only the lots matching "${scanSearchText}" from every open auction listed below — one background job. Everything else in each auction stays out.`}
                    style={isMobile ? { flex: '1 1 100%', padding: 10, fontSize: 15 }
                                    : { padding: '8px 18px' }}>
              Import {matchingImportTotal} of &quot;{scanSearchText}&quot;
            </button>
          )}
          {importAllCandidates.length > 1 && (
            <button type="button" onClick={() => handleImportAll(true)}
                    data-track="Import BOLO matches"
                    title="Import only lots whose title matches your BOLO brand list. The match is free regex over the title the fetch already returned, so this costs the same as a full import and simply keeps fewer rows."
                    style={isMobile ? { flex: '1 1 100%', padding: 10, fontSize: 15 }
                                    : { padding: '8px 18px' }}>
              Import BOLO matches ({importAllCandidates.length}
              {scanCategoryId !== -1 && scanCategoryName ? ` · ${scanCategoryName}` : ''})
            </button>
          )}
          <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 13, whiteSpace: 'nowrap' }}
                 title="Shipping analysis found these don't ship (or won't ship into the US), and they're outside your pickup radius — nothing you could actually buy">
            <input
              type="checkbox"
              checked={hideUnshippable}
              onChange={(ev) => setHideUnshippable(ev.target.checked)}
              data-track="Hide no-ship outside my radius"
            /> Hide no-ship outside my radius
            {hideUnshippable && auctions.length - visibleAuctions.length > 0 && (
              <span style={{ color: 'var(--muted)' }}>
                ({auctions.length - visibleAuctions.length} hidden)
              </span>
            )}
          </label>
          {dismissedList.length > 0 && (
            <details className="picker" style={{ position: 'relative' }}>
              <summary style={{ fontSize: 13 }}
                       title="Auctions you've forgotten. Scans skip these — restore one to see it again.">
                Forgotten ({dismissedList.length}) ▾
              </summary>
              <div className="panel">
                {dismissedList.map((d) => (
                  <div key={d.hibid_id}
                       style={{ display: 'flex', gap: 6, alignItems: 'center',
                                padding: '6px 4px', fontSize: 13 }}>
                    <span style={{ lineHeight: 1.3, flex: 1 }}>
                      {d.name || `HiBid auction ${d.hibid_id}`}
                    </span>
                    {/* type=button: this panel lives inside the scan form,
                        and a default submit button fires a HiBid scan. */}
                    <button type="button"
                            onClick={() => restoreAuction(d.hibid_id)}
                            title="Show this auction again in future scans"
                            style={{ padding: '2px 8px', fontSize: 12 }}>
                      Restore
                    </button>
                  </div>
                ))}
              </div>
            </details>
          )}
        </div>
        </form>
        )}
        {listedAuctions === 0 && !anyBusy && (view === 'saved' ? (
          <div className="empty-state" style={{ marginTop: '0.75rem' }}>
            <div><strong>No saved auctions yet.</strong></div>
            <div style={{ marginTop: 4 }}>
              An auction lands here once you've imported at least one item from it.
            </div>
            <button className="primary" style={{ marginTop: 12 }}
                    onClick={() => setView('auctions')}>
              Search auctions
            </button>
          </div>
        ) : (
          <div className="empty-state" style={{ marginTop: '0.75rem' }}>
            <div><strong>No auctions on screen yet.</strong></div>
            <div style={{ marginTop: 4 }}>
              Pick a category or radius above and press <strong>Scan auctions</strong> to
              see what's closing near you.
            </div>
          </div>
        ))}
        {isMobile && view === 'saved' && savedUnpriced.lots > 0 && (
          <div style={{ marginTop: '0.75rem' }}>
            <button className="primary"
                    disabled={!!busy['comps-all-saved']}
                    onClick={runBusy('comps-all-saved', 'Counting unpriced items…',
                                     handleCompsAllSaved)}
                    data-track="Price all saved with comps (no AI)"
                    title="Look up sold comps for every unpriced lot across your saved auctions - no AI. Asks first only over 500 lots"
                    style={isMobile ? { width: '100%', padding: 10, fontSize: 15 }
                                    : { padding: '8px 18px' }}>
              {busy['comps-all-saved']
                ? <><span className="spinner" />Counting…</>
                : `Price ${savedUnpriced.lots.toLocaleString()} across ${savedUnpriced.auctions} saved auction${savedUnpriced.auctions === 1 ? '' : 's'} with comps (no AI)`}
            </button>
          </div>
        )}
        {forgetPicks.size > 0 && (
          <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 10,
                        margin: '0.75rem 0 0', fontSize: 13 }}>
            <strong>{forgetPicks.size} selected</strong>
            <button type="button" className="danger" data-track="Forget selected auctions"
                    onClick={forgetSelected}>
              Forget {forgetPicks.size} selected
            </button>
            <button type="button" data-track="Clear auction ticks"
                    onClick={() => setForgetPicks(new Set())}>Clear</button>
          </div>
        )}
        {listedAuctions > 0 && (isMobile ? (
          <details style={{ marginTop: '0.75rem' }} open={!selectedAuctions.length}>
            <summary style={{ fontWeight: 600, padding: '4px 0' }}>
              Auctions ({listedAuctions})
            </summary>
            {auctionRowsForDisplay.slice(0, auctionLimit).map((a) => a.header ? (
              <div key={`hdr-${a.header}`} style={{ marginTop: 12 }}>
                <button className="bare"
                        onClick={() => toggleSection(a.sectionKey)}
                        aria-expanded={!a.collapsed}
                        title={a.collapsed ? 'Show these auctions' : 'Hide these auctions'}
                        style={{ fontWeight: 700, fontSize: 15, padding: 0 }}>
                  {a.collapsed ? '▸' : '▾'} {a.header}
                </button>
              </div>
            ) : (
              <div key={a.id}
                   className="card"
                   style={{ marginTop: 8,
                            background: selectedAuctions.includes(a.id)
                              ? 'var(--highlight)' : undefined }}>
                <div style={{ fontWeight: 600, display: 'flex', alignItems: 'center', gap: 6 }}>
                  <input type="checkbox" checked={forgetPicks.has(a.id)}
                         onChange={() => toggleForgetPick(a.id)}
                         data-track="Tick auction (forget selected)"
                         aria-label={`Select ${a.name} to forget it with others`} />
                  <button
                    data-track={a.favorite ? 'Unwatch auction house' : 'Watch auction house'}
                    aria-label={`Watch ${a.auctioneer || 'this auction house'}`}
                    aria-pressed={!!a.favorite}
                    className="bare"
                    onClick={() => toggleFavorite(a)}
                    disabled={!a.auctioneer_id}
                    title={!a.auctioneer_id
                      ? 'Auction house unknown — re-scan to pick it up'
                      : a.favorite
                        ? `Unwatch ${a.auctioneer || 'this house'}`
                        : `Watch ${a.auctioneer || 'this house'} — its sales sort to the top`}
                    style={{
                      fontSize: 15, lineHeight: 1,
                      cursor: a.auctioneer_id ? 'pointer' : 'default',
                      opacity: a.auctioneer_id ? 1 : 0.3,
                      filter: a.favorite ? 'none' : 'grayscale(1)',
                    }}>
                    {a.favorite ? '★' : '☆'}
                  </button>
                  <a className="auction-name" href={a.source_url} target="_blank" rel="noreferrer">{a.name}</a>
                  <button
                    className="bare"
                    onClick={() => confirmForget(a)}
                    data-track="Forget auction"
                    aria-label={`Forget ${a.name}`}
                    title="Forget this auction — it won't come back in future scans"
                    style={{
                      marginLeft: 'auto', padding: '0 2px', fontSize: 14,
                      lineHeight: 1, color: 'var(--muted)',
                    }}>
                    ✕
                  </button>
                </div>
                <div style={{ fontSize: 13, color: 'var(--muted)', margin: '4px 0' }}>
                  {nearEnough(a) && (
                    <span className="group-drive" style={{ color: 'var(--text)' }}>
                      <CarIcon /> {formatDrive(a.drive_minutes)} ·{' '}
                    </span>
                  )}
                  {isClosed(a) ? 'CLOSED · ' : ''}{placeOf(a)} · {a.lot_count?.toLocaleString() ?? '—'} lots
                  · closes {a.closing_date ? closeTime(a.closing_date) : '—'}
                  {a.buyer_premium_mult ? ` · ${Math.round((a.buyer_premium_mult - 1) * 100)}% premium` : ''}
                  {houseRatioLabel(a.estimate_ratio, a.estimate_ratio_n) && (
                    <span title={houseRatioTitle(a.estimate_ratio, a.estimate_ratio_n)}
                          style={{ cursor: 'help' }}>
                      {' · '}{houseRatioLabel(a.estimate_ratio, a.estimate_ratio_n)}
                    </span>
                  )}
                  {matchCaption(a)}
                  {shipBadge(a) ? ` · ${shipBadge(a).text}` : ''}
                </div>
                <div style={{ fontSize: 12, color: 'var(--muted)', marginBottom: 4 }}>
                  {auctionState(a).text}
                </div>
                {auctionState(a).pct !== null && (
                  <div style={{ height: 6, borderRadius: 3, background: 'var(--badge-bg)',
                                overflow: 'hidden', marginBottom: 6 }}>
                    <div style={{ height: '100%', width: `${auctionState(a).pct}%`,
                                  background: 'var(--link)' }} />
                  </div>
                )}
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  {importButtonLabel(a) && (
                  <button style={{ flex: '1 1 90px', minWidth: 90, padding: 8 }}
                          onClick={() => handleImport(a.id)}>
                    {importButtonLabel(a)}
                  </button>
                  )}
                  {a.imported_at && (
                    <>
                      <button style={{ flex: '1 1 70px', minWidth: 70, padding: 8 }}
                              onClick={() => openAuctionItems(a.id)}>View</button>
                      <button style={{ flex: '1 1 90px', minWidth: 90, padding: 8 }}
                              disabled={!a.lots_unpriced || !!busy[`comps-${a.id}`]}
                              onClick={runBusy(`comps-${a.id}`, 'Counting unpriced items…', () => handleCompsAuction(a.id))}
                              title="Look up sold comps for this auction's unpriced lots - no AI. Asks first only over 500 lots">{enrichAllLabel(a)}</button>
                    </>
                  )}
                </div>
              </div>
            ))}
            {auctionRowsForDisplay.length > auctionLimit && (
              <button style={{ width: '100%', padding: 8, marginTop: 8 }}
                      onClick={() => setAuctionLimit((n) => n + 50)}>
                Show more auctions ({auctionRowsForDisplay.length - auctionLimit} more)
              </button>
            )}
          </details>
        ) : (
          <table className="data-table" style={{ marginTop: '0.75rem' }}>
            <thead style={{
              position: 'sticky', top: 'var(--statusbar-h, 0px)', zIndex: 10,
              background: 'var(--card-bg)',
            }}>
              <tr>
                <th style={{ width: 28 }}>
                  <input type="checkbox" data-track="Tick all auctions (forget selected)"
                         aria-label="Select every auction on screen"
                         checked={(() => {
                           const shown = auctionRowsForDisplay.slice(0, auctionLimit).filter((a) => !a.header)
                           return shown.length > 0 && shown.every((a) => forgetPicks.has(a.id))
                         })()}
                         onChange={(ev) => setForgetPicks(ev.target.checked
                           ? new Set(auctionRowsForDisplay.slice(0, auctionLimit)
                               .filter((a) => !a.header).map((a) => a.id))
                           : new Set())} />
                </th>
                <th>Auction</th>
                <th>Where</th>
                <th className="num">Lots</th><th>Closes</th>
                <th className="num">Premium</th><th></th>
                <th style={{ whiteSpace: 'nowrap' }}>
                  {view === 'saved' && savedUnpriced.lots > 0 && (
                    <button
                      disabled={!!busy['comps-all-saved']}
                      onClick={runBusy('comps-all-saved', 'Counting unpriced items…',
                                       handleCompsAllSaved)}
                      data-track="Price all saved with comps (no AI)"
                      title={`Sold comps for every unpriced lot across ${savedUnpriced.auctions} saved auctions - no AI. Asks first only over 500 lots.`}
                      style={{ fontSize: 12, padding: '3px 9px' }}>
                      {busy['comps-all-saved']
                        ? <><span className="spinner" />Counting…</>
                        : `Price all ${savedUnpriced.lots.toLocaleString()}`}
                    </button>
                  )}
                </th>
              </tr>
            </thead>
            <tbody>
              {auctionRowsForDisplay.slice(0, auctionLimit).map((a) => a.header ? (
                <tr key={`hdr-${a.header}`}>
                  <td colSpan={8} style={{ paddingTop: 12, background: 'var(--bg)' }}>
                    <button className="bare"
                            onClick={() => toggleSection(a.sectionKey)}
                            aria-expanded={!a.collapsed}
                            title={a.collapsed ? 'Show these auctions' : 'Hide these auctions'}
                            style={{ fontWeight: 700, fontSize: 14, padding: 0 }}>
                      {a.collapsed ? '▸' : '▾'} {a.header}
                    </button>
                  </td>
                </tr>
              ) : (
                <tr key={a.id}
                    style={{
                      background: selectedAuctions.includes(a.id) || forgetPicks.has(a.id)
                        ? 'var(--highlight)' : undefined,
                    }}>
                  <td>
                    <input type="checkbox" checked={forgetPicks.has(a.id)}
                           onChange={() => toggleForgetPick(a.id)}
                           data-track="Tick auction (forget selected)"
                           aria-label={`Select ${a.name} to forget it with others`} />
                  </td>
                  <td style={{ paddingRight: 12 }}>
                    <a className="auction-name" href={a.source_url} target="_blank" rel="noreferrer">{a.name}</a>
                    <div style={{ fontSize: 11, color: 'var(--muted)' }}>{auctionState(a).text}</div>
                  </td>
                  <td style={{ paddingRight: 12 }}>
                    {isClosed(a) && <strong>CLOSED<br /></strong>}
                    {placeOf(a)}{fulfillment(a) ? ` (${fulfillment(a)})` : ''}
                    {nearEnough(a) && (
                      <div className="group-drive" title="One way from your drive-from address, typical traffic">
                        <CarIcon /> {formatDrive(a.drive_minutes)}
                      </div>
                    )}
                    {shipBadge(a) && (
                      <div style={{ fontSize: 11, color: 'var(--muted)' }}
                           title={shipBadge(a).tip}>{shipBadge(a).text}</div>
                    )}
                    {houseRatioLabel(a.estimate_ratio, a.estimate_ratio_n) && (
                      <div style={{ fontSize: 11, color: 'var(--muted)', cursor: 'help' }}
                           title={houseRatioTitle(a.estimate_ratio, a.estimate_ratio_n)}>
                        {houseRatioLabel(a.estimate_ratio, a.estimate_ratio_n)}
                      </div>
                    )}
                  </td>
                  <td className="num">
                    {a.lot_count?.toLocaleString() ?? '—'}
                    {a.lots_imported > 0 && (
                      <div style={{ fontSize: 11, color: 'var(--muted)' }}>{a.lots_imported.toLocaleString()} imported</div>
                    )}
                    {matchCountFor(a, scanCategoryId, scanSearchText) != null && (
                      <div style={{ fontSize: 11, color: 'var(--muted)' }}>
                        {matchCountFor(a, scanCategoryId, scanSearchText)} match
                      </div>
                    )}
                  </td>
                  <td style={{ whiteSpace: 'nowrap' }}>
                    {a.closing_date ? closeTime(a.closing_date) : '—'}
                  </td>
                  <td className="num">
                    {a.buyer_premium_mult ? `${Math.round((a.buyer_premium_mult - 1) * 100)}%` : '—'}
                  </td>
                  <td style={{ whiteSpace: 'nowrap' }}>
                    {importButtonLabel(a) && <button onClick={() => handleImport(a.id)}>{importButtonLabel(a)}</button>}{' '}
                    <button className="bare"
                            onClick={() => confirmForget(a)}
                            data-track="Forget auction"
                            aria-label={`Forget ${a.name}`}
                            title="Forget this auction — it won't come back in future scans"
                            style={{ color: 'var(--muted)', padding: '0 2px' }}>
                      ✕
                    </button>
                  </td>
                  <td style={{ whiteSpace: 'nowrap' }}>
                    {a.imported_at && (
                      <>
                        <button onClick={() => openAuctionItems(a.id)}>View</button>{' '}
                        <button disabled={!a.lots_unpriced || !!busy[`comps-${a.id}`]}
                                onClick={runBusy(`comps-${a.id}`, 'Counting unpriced items…', () => handleCompsAuction(a.id))}
                              title="Look up sold comps for this auction's unpriced lots - no AI. Asks first only over 500 lots">{enrichAllLabel(a)}</button>
                      </>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ))}
        {!isMobile && auctionRowsForDisplay.length > auctionLimit && (
          <button style={{ marginTop: 8 }} onClick={() => setAuctionLimit((n) => n + 50)}>
            Show more auctions ({auctionRowsForDisplay.length - auctionLimit} more)
          </button>
        )}
      </section>
      )}

      {view === 'queue' && <QueueView isMobile={isMobile} />}

      {/* Live is the same table over a different set, so it renders through
          the same panel. */}
      {(view === 'items' || view === 'live') && (<>
      <section style={{ marginBottom: 6, display: 'flex',
                        flexDirection: 'column', gap: 6 }}>
        {/* Row 1: scope (auctions + category) on the left, bulk actions on
            the right — one wrapping row so the controls stop eating the
            viewport before any results show. */}

        {/* Row 2: the two lenses used every session, and one door to
            everything else. The usage log decided the split: "Gold mines
            only" was toggled 56 times in five days, the seven hide rules
            between 0 and 16 times each - set once and looked past. They all
            still work exactly as before; they just stop taking screen space.
            Visible label text is unchanged on every control, because the
            usage tracker names checkboxes by it. */}

        {lots.length === 0 && (<>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
          {invScope}{invImportMissing}{invLenses}{invActions}
        </div>
        {invPanel}
        </>)}

      </section>

      {/* One quiet line, not a banner: what's in view and how to widen it.
          "Back to auctions" is gone — the Auctions tab is right there. */}
      {(selectedAuctions.length > 0 || lotTotal > lots.length || lots.length === 0) && (
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
                    fontSize: 13, color: 'var(--muted)', margin: '2px 0 8px' }}>
        {selectedAuctions.length ? (
          <>
            <span>
              {selectedAuctions.length === 1
                ? <>Catalogue of <strong style={{ color: 'var(--text)' }}>{auctionIndex[selectedAuctions[0]] ?? 'this auction'}</strong></>
                : <>Items from <strong style={{ color: 'var(--text)' }}>{selectedAuctions.length} selected auctions</strong></>}
              {categoryFilter && <> in <strong style={{ color: 'var(--text)' }}>{categoryFilter}</strong></>}
              {' '}— {(lotTotal || lots.length).toLocaleString()} lot{(lotTotal || lots.length) === 1 ? '' : 's'} imported
            </span>
            <button style={{ fontSize: 12, padding: '2px 8px' }}
                    onClick={() => setSelectedAuctions([])}>
              Show every auction
            </button>
          </>
        ) : (
          <span>
            <strong style={{ color: 'var(--text)' }}>{lotTotal.toLocaleString()} items</strong>
            {' imported across'}
            {' '}{new Set(lots.map((l) => l.auction_id)).size} auctions
            {lotTotal > lots.length && (
              <em>
                {' '}— showing the first {lots.length.toLocaleString()}; open one
                auction, or filter, to narrow it down
              </em>
            )}
          </span>
        )}
      </div>
      )}
      {lots.length === 0 ? (
        lotsLoadState === 'loading' ? (
          <p style={{ color: 'var(--muted)' }}><span className="spinner" /> Loading your items…</p>
        ) : lotsLoadState === 'error' || lotTotal > 0 ? (
          <div className="empty-state">
            <div>
              Couldn't load your {lotTotal ? lotTotal.toLocaleString() : ''} items —
              the server is probably busy with a big job right now.
            </div>
            <button onClick={loadLots} style={{ marginTop: 10 }}>Try again</button>
          </div>
        ) : view === 'live' ? (
          <div className="empty-state">
            <div><strong>No auction is live.</strong></div>
            <div style={{ marginTop: 4 }}>
              An auction goes live by itself an hour before any of its lots closes. To go
              live sooner, switch <strong>Live</strong> on in its header in{' '}
              <strong>My Inventory</strong>. Live auctions refresh their bids every minute and
              show up here.
            </div>
            <button className="primary" style={{ marginTop: 12 }}
                    onClick={() => setView('items')}>
              My Inventory
            </button>
          </div>
        ) : (
          <div className="empty-state">
            <div><strong>Nothing imported yet.</strong></div>
            <div style={{ marginTop: 4 }}>
              Go to <strong>Auctions</strong>, find an auction, and press{' '}
              <strong>Import</strong> — its lots land here.
            </div>
            <button className="primary" style={{ marginTop: 12 }}
                    onClick={() => setView('auctions')}>
              Find auctions
            </button>
          </div>
        )
      ) : (
        <LotTable key={filterView} viewKey={filterView} liveView={view === 'live'}
                  lots={visibleLots} onLotUpdated={handleLotUpdated} onRefresh={loadLots}
                  toolbar={<>{invScope}{invLenses}</>}
                  toolbarEnd={invActions}
                  toolbarAllLots={invImportMissing}
                  phoneFilters={invFiltersButton}
                  phoneBehindFilters={<>{invScope}{invGold}{invClosing}</>}
                  filtersOpen={filtersOpen}
                  loadedByAuction={loadedByAuction}
                  onSetLive={async (id, on) => {
                    try {
                      rememberAuctions([await setAuctionLive(id, on)])
                    } catch (e) { alertOnce(e.message) }
                  }}
                  onShowFilters={() => {
                    setFiltersOpen(true)
                    window.scrollTo?.({ top: 0, behavior: 'smooth' })
                  }}
                  onImportMissing={(id) => handleImport(id, -1, '', { stay: true })}
                  panel={invPanel}
                  auctions={importedRows}
                  driveFrom={driveFrom}
                  driveAvailable={driveAvailable}
                  onSaveDriveFrom={async (address, label) => {
                    const r = await saveDriveFrom(address, label)
                    setDriveFrom({ address: r.address, label: r.label })
                    // New drive times ride on the auction rows.
                    rememberAuctions(await fetchAuctions(), { full: true })
                    return r
                  }}
                  onClearDriveFrom={async () => {
                    await clearDriveFrom()
                    setDriveFrom(null)
                    rememberAuctions(await fetchAuctions(), { full: true })
                  }}
                  onSelectAuction={(id) => {
                    // Jump back to the top: the change happens above the
                    // rows, and from halfway down a list it looked like
                    // nothing had happened.
                    setSelectedAuctions([id])
                    window.scrollTo?.({ top: 0, behavior: 'smooth' })
                  }}
                  onLotTouched={markTouched} />
      )}
      </>)}
      </main>
    </div>
  )
}
