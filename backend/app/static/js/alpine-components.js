/**
 * Alpine components, so the CSP-friendly build can be used.
 *
 * The standard Alpine build compiles every x-* attribute with
 * `new AsyncFunction(...)`, which is why the Content-Security-Policy needed
 * 'unsafe-eval'. That single directive re-permits the whole class of attack
 * the policy exists to stop, so the expressions move here instead.
 *
 * The CSP build's evaluator is a single lookup:
 *
 *     completeScope[expression]
 *
 * That is the entire grammar. One bare name. No operators, no literals, no
 * arguments, and no dot access: `x-text="user.name"` looks for a scope key
 * literally called "user.name" and finds nothing. So every expression in the
 * templates is now a property or a method defined in a component here, and
 * anything derived is a getter.
 *
 * Two consequences worth knowing before editing a template:
 *
 *   - A component takes no arguments, because `x-data="thing(1)"` is a call
 *     expression and would not parse. Values from the server arrive as data
 *     attributes and are read in init().
 *   - Inside x-for the scope holds only the loop variables, so per-item
 *     fields need a nested component whose getters flatten them. See
 *     toastItem.
 */

/**
 * A two-way binding target for x-model.
 *
 * The CSP build cannot assign to an expression: to write a value back it
 * checks whether the expression resolved to an object carrying get and set,
 * and calls those. A plain property therefore reads fine and silently never
 * saves, which is the kind of bug that passes a page load and fails a form.
 *
 * So every x-model target is a getter returning modelFor(this, 'field').
 */
const modelAccessors = new WeakMap()

function modelFor(component, key) {
    // Cached, so the same accessor object comes back every time.
    //
    // Returning a fresh object on each read made Alpine see the binding as
    // changed on every evaluation, so its x-model effect wrote the model's
    // value back into the input again and again. Type fast enough, into a
    // field whose model has not caught up yet, and the write lands on top of
    // the characters: the field empties itself and the form submits blank.
    //
    // Keyed on the component through a WeakMap rather than a property on it,
    // because a property would go through Alpine's reactive proxy and become
    // a dependency of everything that reads it.
    let byKey = modelAccessors.get(component)
    if (!byKey) {
        byKey = new Map()
        modelAccessors.set(component, byKey)
    }

    let accessor = byKey.get(key)
    if (!accessor) {
        accessor = {
            get: () => component[key],
            set: (value) => { component[key] = value },
        }
        byKey.set(key, accessor)
    }
    return accessor
}

/** Where the dashboard keeps the tab chosen in each breakdown card. */
const TAB_STORAGE_KEY = 'argus:dashboard-tabs'

/** A row's share of the total, as the lists print it. */
function shareOf(part, total) {
    return total ? `${Math.round((part / total) * 100)}%` : '0%'
}

/**
 * A referrer as a host and path, not as a URL.
 *
 * "https://www.google.com/" is "google.com" to anybody reading a list of
 * where visitors came from; the scheme, the www and the trailing slash are
 * the same on every row and say nothing. The path stays, because
 * reddit.com/r/coffee and reddit.com/r/espresso are different sources. The
 * query string and fragment go, since they are mostly tracking noise.
 *
 * Anything that is not a web address (an app referrer, a word the tracker
 * was handed) is shown as it was stored.
 */
function referrerParts(referrer) {
    const raw = String(referrer || '').trim()
    const match = /^https?:\/\/([^/?#]+)([^?#]*)/i.exec(raw)
    if (!match) return null
    const host = match[1].toLowerCase().replace(/^www\./, '').replace(/:\d+$/, '')
    return { host, path: match[2].replace(/\/+$/, '') }
}

function referrerName(referrer) {
    const parts = referrerParts(referrer)
    if (!parts) return String(referrer || '')
    return parts.host + parts.path
}

// Hosts that have a mark of their own in the icon font. Matched against the
// host and its parent domains, never as a substring: "t.co" as a substring
// is in reddit.com and pinterest.com, which is how Reddit got a bird.
const REFERRER_ICONS = {
    'google.com': 'fab fa-google',
    'facebook.com': 'fab fa-facebook', 'fb.com': 'fab fa-facebook', 'fb.me': 'fab fa-facebook',
    'instagram.com': 'fab fa-instagram',
    'twitter.com': 'fab fa-twitter', 'x.com': 'fab fa-twitter', 't.co': 'fab fa-twitter',
    'reddit.com': 'fab fa-reddit-alien', 'redd.it': 'fab fa-reddit-alien',
    'linkedin.com': 'fab fa-linkedin', 'lnkd.in': 'fab fa-linkedin',
    'github.com': 'fab fa-github',
    'ycombinator.com': 'fab fa-hacker-news',
    'youtube.com': 'fab fa-youtube', 'youtu.be': 'fab fa-youtube',
    'pinterest.com': 'fab fa-pinterest',
    'tiktok.com': 'fab fa-tiktok',
    'yahoo.com': 'fab fa-yahoo',
    'bing.com': 'fab fa-microsoft',
    'wikipedia.org': 'fab fa-wikipedia-w',
    'medium.com': 'fab fa-medium',
    'stackoverflow.com': 'fab fa-stack-overflow',
    'producthunt.com': 'fab fa-product-hunt',
    't.me': 'fab fa-telegram', 'telegram.org': 'fab fa-telegram',
    'slack.com': 'fab fa-slack',
    'discord.com': 'fab fa-discord',
}
// Search engines without a mark in the font get a magnifying glass, which
// says what they are without pretending to be somebody's logo.
const SEARCH_HOSTS = [
    'duckduckgo.com', 'ecosia.org', 'startpage.com', 'search.brave.com',
    'kagi.com', 'qwant.com', 'baidu.com', 'yandex.com', 'yandex.ru',
]
const NEUTRAL_REFERRER_ICON = 'fas fa-globe'

// The search engines listed by brand rather than by domain (#169), and
// what their row says.
const SOURCE_NAMES = { google: 'Google', yahoo: 'Yahoo', yandex: 'Yandex' }

/** The mark for a source: a brand, or a host as a referrer would have. */
function sourceIcon(source) {
    if (source === 'google') return 'fab fa-google'
    if (source === 'yahoo') return 'fab fa-yahoo'
    if (source === 'yandex') return 'fas fa-magnifying-glass'
    return referrerIcon(`https://${source}/`)
}

function referrerIcon(referrer) {
    const parts = referrerParts(referrer)
    if (!parts) return NEUTRAL_REFERRER_ICON
    // google.se, google.co.uk and the rest of the country domains.
    if (/(^|\.)google\.[a-z]{2,3}(\.[a-z]{2})?$/.test(parts.host)) return 'fab fa-google'
    const labels = parts.host.split('.')
    for (let i = 0; i < labels.length - 1; i += 1) {
        const domain = labels.slice(i).join('.')
        if (REFERRER_ICONS[domain]) return REFERRER_ICONS[domain]
        if (SEARCH_HOSTS.includes(domain)) return 'fas fa-magnifying-glass'
    }
    return NEUTRAL_REFERRER_ICON
}

/**
 * A component made of a shared part and its own.
 *
 * Not an object spread: a spread reads every getter once and copies the
 * answer, and these components are mostly getters that have to be asked
 * again for each element. The property descriptors are copied instead.
 */
function composed(...parts) {
    const component = {}
    parts.forEach((part) => {
        Object.defineProperties(component, Object.getOwnPropertyDescriptors(part))
    })
    return component
}

/**
 * The tabs of the breakdown cards, on the owner's analytics page and on the
 * shared one. A tab is a button naming its card and itself (data-card,
 * data-tab), and a panel carries the same two attributes.
 */
function breakdownTabs() {
    return {
        // The tab shown in each breakdown card, by the card's name. Filled
        // by restoreTabs() from the markup, which is where the cards are listed.
        cardTabs: {},

        /**
         * Every card starts on the tab the markup marks as selected, unless
         * this browser remembers another one for it. A filter reloads the
         * page, and a card that jumped back to its first tab on every click
         * in it would be unusable, so the choice has to outlive the page.
         *
         * A remembered tab that the page no longer has (a renamed tab, a
         * list that is not rendered) is ignored, or the card would show
         * nothing at all.
         */
        restoreTabs() {
            let stored = {}
            try {
                stored = JSON.parse(window.localStorage.getItem(TAB_STORAGE_KEY) || '{}') || {}
            } catch (error) {
                stored = {}
            }
            const tabs = {}
            const all = [...this.$el.querySelectorAll('[role="tab"][data-card]')]
            all.forEach((tab) => {
                if (tab.getAttribute('aria-selected') === 'true') tabs[tab.dataset.card] = tab.dataset.tab
            })
            all.forEach((tab) => {
                if (stored[tab.dataset.card] === tab.dataset.tab) tabs[tab.dataset.card] = tab.dataset.tab
            })
            this.cardTabs = tabs
        },

        get isTabActive() {
            const data = this.$el.dataset
            return this.cardTabs[data.card] === data.tab
        },
        /** aria-selected for a tab; .tab-strip styles the selected one. */
        get tabSelected() { return this.isTabActive ? 'true' : 'false' },
        selectTab(event) {
            const data = event.currentTarget.dataset
            this.cardTabs = { ...this.cardTabs, [data.card]: data.tab }
            // Private mode and a full or blocked store all throw here. The
            // tab still changes; it is only not remembered.
            try {
                window.localStorage.setItem(TAB_STORAGE_KEY, JSON.stringify(this.cardTabs))
            } catch (error) { /* not remembered */ }
        },
    }
}

document.addEventListener('alpine:init', () => {

    /**
     * Anything that opens and closes: dropdown, modal, mobile menu, panel.
     *
     * One component rather than a dozen near-identical ones, because they all
     * held a single boolean under a different name (showAddModal, sidebarOpen,
     * mobileMenuOpen) and differed in nothing else.
     */
    Alpine.data('disclosure', () => ({
        open: false,
        toggle() { this.open = !this.open },
        show() { this.open = true },
        close() { this.open = false },
        get isOpen() { return this.open },
        get isClosed() { return !this.open },
        /** The sidebar slides rather than appearing, so it needs a class. */
        get slideClass() {
            return this.open ? 'translate-x-0' : '-translate-x-full'
        },
    }))

    /**
     * The toast stack.
     *
     * Toasts arrive as a window event from dashboard.js and disappear on their
     * own. The timer is kept per toast rather than shifting the oldest after a
     * fixed delay: with the old arrangement, two toasts a second apart made
     * the first timer remove the second one.
     */
    Alpine.data('toasts', () => ({
        toasts: [],
        nextId: 0,

        init() {
            window.addEventListener('toast', (event) => this.add(event.detail))
        },

        add(detail) {
            const toast = {
                id: this.nextId++,
                message: (detail && detail.message) || '',
                type: (detail && detail.type) || 'info',
            }
            this.toasts.push(toast)
            setTimeout(() => this.remove(toast.id), 5000)
        },

        remove(id) {
            this.toasts = this.toasts.filter((t) => t.id !== id)
        },
    }))

    /**
     * One toast, flattened.
     *
     * Exists only because the CSP build cannot read `toast.message` inside the
     * x-for. The loop variable is in scope, so a nested component can reach it
     * through `this` and expose plain names.
     */
    Alpine.data('toastItem', () => ({
        get message() { return this.toast.message },
        get isError() { return this.toast.type === 'error' },
        get isNotError() { return this.toast.type !== 'error' },
        get borderClass() {
            return this.isError ? 'border-red-500' : 'border-blue-500'
        },
        get ariaLive() { return this.isError ? 'assertive' : 'polite' },
    }))

    /**
     * The revenue page's range and currency pickers.
     *
     * Both are read from data attributes rather than passed as arguments,
     * since a component cannot take any. Changing either reloads the page with
     * the new query string, which is what the old inline handler did.
     */
    Alpine.data('revenueControls', () => ({
        range: '',
        currency: '',

        init() {
            this.range = this.$el.dataset.range || ''
            this.currency = this.$el.dataset.currency || ''
        },

        get currentCurrency() { return this.currency },

        /**
         * Highlights whichever range button this is on.
         *
         * A getter cannot take an argument, so the button says which range it
         * represents in a data attribute and this reads it off $el. Alpine
         * injects $el per element, so each button gets its own answer from the
         * one getter.
         */
        get rangeClass() {
            const mine = this.$el.dataset.value
            return mine === this.range
                ? 'bg-blue-50 text-blue-700 border-blue-300'
                : 'bg-white text-gray-700 border-gray-300'
        },

        reload() {
            const url = new URL(window.location.href)
            url.searchParams.set('range', this.range)
            url.searchParams.set('currency', this.currency)
            window.location.href = url.toString()
        },

        /**
         * Applies a filter whose name and value are on the clicked element.
         *
         * Used by the server-rendered country, device and browser lists. The
         * value used to be rendered by Jinja into a JavaScript string literal
         * inside the attribute, so a country name containing an apostrophe
         * ended the string.
         */
        applyFilterFromData(event) {
            const el = event.currentTarget
            const name = el.dataset.filter
            this.filters[name] = el.dataset.value !== undefined
                ? el.dataset.value
                : el.dataset[name]
            this.updateDashboard()
        },

        /** Highlights a server-rendered row when its filter is the active one. */
        get serverRowClass() {
            const el = this.$el
            const name = el.dataset.filter
            const value = el.dataset.value !== undefined
                ? el.dataset.value
                : el.dataset[name]
            return this.filters[name] === value
                ? 'bg-blue-50 border-l-4 border-blue-500'
                : ''
        },

        chooseRange(event) {
            this.range = event.currentTarget.dataset.value
            this.reload()
        },

        chooseCurrency(event) {
            this.currency = event.currentTarget.dataset.value
            this.reload()
        },
    }))
})

document.addEventListener('alpine:init', () => {

    /**
     * The goals page: list, create, edit, delete.
     *
     * The form fields are flat (formName, formEventName) rather than a nested
     * formData object, because x-model has the same one-name restriction as
     * every other binding and `x-model="formData.name"` would look for a key
     * called "formData.name".
     */
    Alpine.data('goalsPage', () => ({
        goals: [],
        createOpen: false,
        deleteOpen: false,
        editingGoal: null,
        deletingGoal: null,
        name: '',
        eventName: '',
        //: 'event' for a goal that counts something the site sends, 'page'
        //: for one that counts a visit to a page.
        kind: 'event',
        pagePath: '',
        //: The properties the event must carry, one "name = value" a line.
        propertyLines: '',
        //: What one conversion is worth, as typed: a string, empty for none.
        value: '',
        currency: '',
        //: Conversions in a day to be told about, as typed; empty for none.
        dailyTarget: '',
        //: The currency the form starts with: the one the site's goals use,
        //: or the one it sells in. From data-value-currency.
        defaultCurrency: '',
        pageQuery: '',
        //: True once the event name has been typed in directly, after which
        //: it stops following the label.
        eventNameEdited: false,

        // x-model targets. See modelFor.
        get formName() { return modelFor(this, 'name') },
        get formEventName() { return modelFor(this, 'eventName') },
        get formPagePath() { return modelFor(this, 'pagePath') },
        get formProperties() { return modelFor(this, 'propertyLines') },
        get formValue() { return modelFor(this, 'value') },
        get formCurrency() { return modelFor(this, 'currency') },
        get formDailyTarget() { return modelFor(this, 'dailyTarget') },
        get hasValueTyped() { return String(this.value ?? '').trim() !== '' },
        get isEventKind() { return this.kind === 'event' },
        get isPageKind() { return this.kind === 'page' },
        get eventKindClass() { return this.kind === 'event' ? 'is-on' : '' },
        get pageKindClass() { return this.kind === 'page' ? 'is-on' : '' },
        get eventKindPressed() { return this.kind === 'event' ? 'true' : 'false' },
        get pageKindPressed() { return this.kind === 'page' ? 'true' : 'false' },
        chooseEvent() { this.kind = 'event' },
        choosePage() { this.kind = 'page' },
        loading: false,
        error: null,

        init() {
            const el = document.getElementById('goals-data')
            this.goals = el ? JSON.parse(el.textContent) : []
            this.defaultCurrency = this.$el.dataset.valueCurrency || ''
            // The period and filters of this page, for the links on the cards.
            this.pageQuery = this.$el.dataset.pageQuery || ''

            this.currency = this.defaultCurrency
        },

        get hasGoals() { return this.goals.length > 0 },
        get hasNoGoals() { return this.goals.length === 0 },
        get isCreateOpen() { return this.createOpen },
        get createModalClass() { return this.createOpen ? '' : 'hidden' },
        get isDeleteOpen() { return this.deleteOpen },
        get hasError() { return !!this.error },
        get isLoading() { return this.loading },
        get isNotLoading() { return !this.loading },
        get modalTitle() { return this.editingGoal ? 'Edit Goal' : 'Create New Goal' },
        get submitLabel() { return this.editingGoal ? 'Update Goal' : 'Create Goal' },
        get saveClass() {
            return this.loading
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },
        get destroyClass() {
            return this.loading
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-red-600 hover:bg-red-700'
        },
        get deletingGoalName() {
            return this.deletingGoal ? this.deletingGoal.name : ''
        },

        resetForm() {
            this.name = ''
            this.eventName = ''
            this.eventNameEdited = false
            this.kind = 'event'
            this.pagePath = ''
            this.propertyLines = ''
            this.value = ''
            this.currency = this.defaultCurrency
            this.dailyTarget = ''
            this.editingGoal = null
            this.error = null
        },

        /**
         * Opens the dialog without clearing it.
         *
         * Clearing on open looks equivalent and is not: if the click handler
         * runs late, which it does while Alpine is still starting on a slow
         * load, the reset lands after the first characters have been typed
         * and wipes them. The form then submits empty, the browser's own
         * validation blocks it, and nothing reaches the server. That is what
         * "the modal re-renders with empty fields" was.
         *
         * Clearing on close does the same job with no such window.
         */
        openCreate() {
            this.createOpen = true
            this.focusName()
        },

        /**
         * Moves focus into the dialog once it is showing.
         *
         * Left on the button that opened it, focus turned the first space
         * typed into a second click on that button. For a goal being edited
         * that click re-ran openEdit and put the old values back over what
         * had been typed.
         *
         * A microtask rather than $nextTick. The dialog's class is applied by
         * Alpine's own microtask, queued when createOpen was set, so this one
         * runs straight after it, with the field visible. $nextTick waits for
         * a timeout on top, and a key pressed in between went to the button:
         * "Order placed" saved as "rder placed". $nextTick stays as the
         * fallback for the case the field was not yet focusable.
         */
        focusName() {
            const focus = () => {
                const field = this.$refs.goalName
                if (!field) return false
                field.focus()
                return document.activeElement === field
            }
            queueMicrotask(() => { if (!focus()) this.$nextTick(focus) })
        },

        openEdit(goal) {
            this.editingGoal = goal
            this.name = goal.name
            this.kind = goal.path_pattern ? 'page' : 'event'
            this.pagePath = goal.path_pattern || ''
            this.eventName = goal.event_name || ''
            this.propertyLines = Object.entries(goal.event_properties || {})
                .map(([key, wanted]) => `${key} = ${wanted}`)
                .join('\n')
            this.value = goal.value === null || goal.value === undefined ? '' : String(goal.value)
            this.currency = goal.value_currency || this.defaultCurrency
            this.dailyTarget = goal.daily_target ? String(goal.daily_target) : ''
            // Editing an existing goal: its event name is already the
            // customer's, and renaming the goal must not silently change the
            // name their site is sending.
            this.eventNameEdited = true
            this.error = null
            this.createOpen = true
            this.focusName()
        },

        openDelete(goal) {
            this.deletingGoal = goal
            this.deleteOpen = true
        },

        closeCreate() {
            this.createOpen = false
            this.resetForm()
        },

        closeDelete() {
            this.deleteOpen = false
            this.deletingGoal = null
        },

        /**
         * Keeps the event name mirroring the label until somebody edits it.
         *
         * The old version only filled it in while it was still empty, and it
         * ran on every keystroke. So typing "Finding proven" set the event
         * name to "f" on the first character and then never touched it again,
         * because it was no longer empty. The goal saved with event_name "f"
         * and matched nothing the site ever sent.
         *
         * Now it re-derives on every keystroke, and stops the moment the
         * event name field is typed in directly.
         */
        generateEventName() {
            if (this.eventNameEdited) return
            this.eventName = this.slugify(this.name)
        },

        /** Marks the event name as the customer's, so it stops following. */
        eventNameTyped() {
            this.eventNameEdited = true
        },

        /**
         * Selects the suggestion when the field is focused, so typing replaces
         * it rather than adding to it.
         *
         * The field is required and carries a placeholder, so the natural
         * thing is to click it and type what you mean. With the derived slug
         * already sitting there, that produced
         * "quote_requestedquote_requested": a goal that saves without
         * complaint and never matches anything the site sends.
         *
         * Only while the value is still the derived one. Once it is the
         * customer's own, coming back to fix a typo should put the cursor
         * where they clicked.
         */
        selectSuggestion(event) {
            if (this.eventNameEdited) return
            event.target.select()
        },

        /**
         * "Beställ via Wolt" gives bestall_via_wolt, not best_ll_via_wolt.
         * Accents are taken off before anything is replaced: NFD splits ä
         * into a and a combining mark, and the mark is what goes. The event
         * name has to match the string the site sends, and an underscore
         * where the ä was is a goal that never converts (#113).
         */
        slugify(value) {
            return (value || '')
                .normalize('NFD')
                .replace(/[\u0300-\u036f]/g, '')
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, '_')
                .replace(/^_+|_+$/g, '')
        },

        async saveGoal() {
            this.loading = true
            this.error = null
            const body = this.kind === 'page'
                ? { name: this.name, path_pattern: this.pagePath.trim() }
                : { name: this.name, event_name: this.eventName }
            if (this.kind === 'event') {
                // "name = value" a line, ":" as well; a line with neither is
                // a name with no value, which the server refuses in words.
                // Always sent, so emptying the field removes them.
                const pairs = {}
                for (const line of String(this.propertyLines || '').split('\n')) {
                    if (!line.trim()) continue
                    const at = line.search(/[=:]/)
                    const key = (at === -1 ? line : line.slice(0, at)).trim()
                    pairs[key] = at === -1 ? '' : line.slice(at + 1).trim()
                }
                body.event_properties = pairs
            }
            // Always sent, null for none: on an update, leaving it out would
            // keep a value somebody has just emptied the field to remove.
            // x-model on a number field may hand over a number or a string.
            const typed = String(this.value ?? '').trim().replace(',', '.')
            body.value = typed === '' ? null : Number(typed)
            body.currency = typed === '' ? null : String(this.currency || '').trim().toUpperCase()
            // The same for the target: emptying the field removes it.
            const target = String(this.dailyTarget ?? '').trim()
            body.daily_target = target === '' ? null : Number(target)

            try {
                const editing = this.editingGoal
                const url = editing
                    ? `/api/v1/analytics/goals/${editing.id}?website_id=${window.WEBSITE_ID}`
                    : `/api/v1/analytics/goals?website_id=${window.WEBSITE_ID}`

                const response = await fetch(url, {
                    method: editing ? 'PUT' : 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                })
                const data = await response.json()

                if (!response.ok) {
                    // A refused field arrives as a list of problems, each
                    // with the sentence the server wrote for the person
                    // typing behind pydantic's own prefix.
                    const first = Array.isArray(data.details) ? data.details[0] : null
                    const refused = first && first.msg
                        ? first.msg.replace(/^Value error, /, '')
                        : null
                    this.error = refused || data.detail || data.message || 'Failed to save goal'
                    return
                }

                // The API calls the value's currency `currency`; on the card
                // that name is the currency of the converters' orders.
                const own = {
                    name: data.name,
                    event_name: data.event_name,
                    path_pattern: data.path_pattern,
                    event_properties: data.event_properties,
                    value: data.value,
                    value_currency: data.currency,
                    daily_target: data.daily_target,
                }
                if (editing) {
                    const index = this.goals.findIndex((g) => g.id === editing.id)
                    // Merged, not replaced: the API answers with the goal
                    // alone, and the card's numbers came with the page.
                    if (index !== -1) this.goals[index] = { ...this.goals[index], ...own }
                } else {
                    this.goals.unshift({
                        id: data.id,
                        created_at: data.created_at,
                        conversions: 0,
                        rate: null,
                        spark: null,
                        ...own,
                    })
                }
                if (own.value_currency) this.defaultCurrency = own.value_currency

                const message = editing
                    ? 'Goal updated successfully'
                    : 'Goal created successfully'
                this.createOpen = false
                this.resetForm()
                window.dispatchEvent(new CustomEvent('toast', { detail: { message } }))
            } catch (error) {
                console.error('Error saving goal:', error)
                this.error = 'Failed to save goal. Please try again.'
            } finally {
                this.loading = false
            }
        },

        async deleteGoal() {
            this.loading = true
            const goal = this.deletingGoal

            try {
                const response = await fetch(
                    `/api/v1/analytics/goals/${goal.id}?website_id=${window.WEBSITE_ID}`,
                    { method: 'DELETE', credentials: 'same-origin' }
                )

                if (!response.ok) {
                    const data = await response.json().catch(() => ({}))
                    window.dispatchEvent(new CustomEvent('toast', {
                        detail: {
                            message: `Failed to delete goal: ${data.detail || 'unknown error'}`,
                            type: 'error',
                        },
                    }))
                    return
                }

                this.goals = this.goals.filter((g) => g.id !== goal.id)
                this.closeDelete()
                window.dispatchEvent(new CustomEvent('toast', {
                    detail: { message: 'Goal deleted successfully' },
                }))
            } catch (error) {
                console.error('Error deleting goal:', error)
                window.dispatchEvent(new CustomEvent('toast', {
                    detail: { message: 'Failed to delete goal. Please try again.', type: 'error' },
                }))
            } finally {
                this.loading = false
            }
        },
    }))

    /**
     * One row of the goals table.
     *
     * The loop variable `goal` is in scope, so this reaches it through `this`
     * and hands the template plain names. The edit and delete buttons do the
     * same thing for the same reason: openEdit(goal) is a call with an
     * argument and cannot appear in an attribute.
     */
    /** 500 as "500", 12.5 as "12.50": cents only when there are any. */
    function goalMoney(amount) {
        const whole = Math.round(amount * 100) % 100 === 0
        return Number(amount).toLocaleString('en-US', {
            minimumFractionDigits: whole ? 0 : 2,
            maximumFractionDigits: 2,
        })
    }

    Alpine.data('goalRow', () => ({
        // True for a moment after this goal converts (see liveConversions).
        justConverted: false,
        // Conversions that arrived while the page was open, on top of the
        // period the server counted. The page only listens when that period
        // runs up to now and nothing is filtered (counts_live in the route).
        live: 0,

        init() {
            window.addEventListener('goal-converted', (event) => {
                // A page goal has no event name, and an event without one
                // must not be taken for it.
                if (!this.goal.event_name) return
                if (!event.detail || event.detail.eventName !== this.goal.event_name) return
                // When the server says which goals converted, only those go
                // up: one event can carry goals asking for other properties.
                const ids = event.detail.goalIds
                if (Array.isArray(ids) && !ids.includes(this.goal.id)) return
                this.live += 1
                this.justConverted = false
                // A frame apart, so a second conversion restarts the pulse.
                requestAnimationFrame(() => { this.justConverted = true })
                setTimeout(() => { this.justConverted = false }, 1600)
            })
        },

        get rowClass() { return this.justConverted ? 'goal-pulse' : '' },

        // Prefixed, and that prefix is the whole point.
        //
        // These used to be called name and eventName, which are also the data
        // fields on goalsPage. Alpine merges the scopes, so openEdit, called
        // from a row, assigned to the row's getter instead of the page's
        // field. A getter with no setter swallows an assignment without a
        // sound, so Edit opened an empty dialog and Update would have written
        // blanks over the goal.
        get rowName() { return this.goal.name },
        get rowEventName() { return this.goal.path_pattern || this.goal.event_name },
        get rowKind() { return this.goal.path_pattern ? 'Page' : 'Event' },
        get hasProperties() {
            return !!this.goal.event_properties && Object.keys(this.goal.event_properties).length > 0
        },
        get rowProperties() {
            return Object.entries(this.goal.event_properties || {})
                .map(([key, wanted]) => `${key} = ${wanted}`)
                .join(', ')
        },
        get rowCreatedAt() {
            return new Date(this.goal.created_at).toLocaleDateString()
        },
        get rowConversions() {
            return ((this.goal.conversions || 0) + this.live).toLocaleString('en-US')
        },
        get hasRate() { return this.goal.rate !== null && this.goal.rate !== undefined },
        get rowRate() { return `${this.goal.rate}% of visitors` },
        // Conversions times the value set on the goal, live conversions
        // included: the count beside it goes up, and so does this.
        get hasWorth() { return this.goal.value !== null && this.goal.value !== undefined },
        get hasTarget() { return !!this.goal.daily_target },
        get rowTarget() {
            return `Tells you at ${Number(this.goal.daily_target).toLocaleString('en-US')} a day`
        },
        get rowWorth() {
            const count = (this.goal.conversions || 0) + this.live
            return `${goalMoney(count * this.goal.value)} ${this.goal.value_currency || ''}`.trim()
        },
        get rowEach() {
            return `worth, at ${goalMoney(this.goal.value)} ${this.goal.value_currency || ''} each`
        },
        // What this goal's converters went on to spend. Shown only when
        // they ordered something: a site without a shop gets no empty line.
        get hasRevenue() { return (this.goal.orders || 0) > 0 },
        get rowRevenue() {
            const amount = (this.goal.revenue || 0).toLocaleString('en-US', {
                minimumFractionDigits: 2, maximumFractionDigits: 2,
            })
            return `${amount} ${this.goal.currency || ''}`.trim()
        },
        get rowOrders() {
            const orders = this.goal.orders || 0
            return `from ${orders.toLocaleString('en-US')} order${orders === 1 ? '' : 's'} by its converters`
        },
        get hasSpark() { return !!this.goal.spark },
        get hasNoSpark() { return !this.goal.spark },
        get sparkLine() { return this.goal.spark ? this.goal.spark.line : '' },
        get sparkArea() { return this.goal.spark ? this.goal.spark.area : '' },
        // The analytics page, over the same period, showing only the
        // visitors who reached this goal.
        get visitsHref() {
            const params = new URLSearchParams(this.pageQuery)
            params.set('goal', String(this.goal.id))
            return `/dashboard/website/${window.WEBSITE_ID}?${params.toString()}`
        },
        edit() { this.openEdit(this.goal) },
        confirmDelete() { this.openDelete(this.goal) },
    }))
})

document.addEventListener('alpine:init', () => {

    /**
     * The public (shared link) dashboard: the period menu and the tabs of
     * the breakdown cards. Nothing here filters or changes anything; a
     * period is a link, and the page is read-only.
     */
    Alpine.data('publicPage', () => composed(breakdownTabs(), {
        dropdownOpen: false,
        label: '',

        init() {
            // The server names the range: it is the one that resolved it.
            this.label = this.$el.dataset.label || 'Last 7 days'
            this.restoreTabs()
        },

        toggleDropdown() { this.dropdownOpen = !this.dropdownOpen },
        closeDropdown() { this.dropdownOpen = false },

        get rangeText() { return this.label },
    }))
})

document.addEventListener('alpine:init', () => {

    /**
     * The team page: who has access, and inviting or removing people.
     *
     * The website id and the current user's address used to be rendered by
     * Jinja straight into the JavaScript. They now arrive as data attributes,
     * which is both required here (a component takes no arguments) and safer:
     * an address containing a quote used to be able to end the expression.
     */
    Alpine.data('teamPage', () => ({
        members: [],
        loading: true,
        error: '',
        userRole: null,
        websiteId: '',
        currentUser: '',
        inviteOpen: false,
        email: '',
        role: 'viewer',
        inviting: false,
        //: The link to send by hand when no invitation email went out, which
        //: is every time on an instance with no email configured.
        inviteLink: '',
        linkCopied: false,

        get inviteEmail() { return modelFor(this, 'email') },
        get inviteRole() { return modelFor(this, 'role') },

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.currentUser = this.$el.dataset.userEmail
            this.loadMembers()
        },

        get isLoading() { return this.loading },
        get hasError() { return !this.loading && !!this.error },
        get isReady() { return !this.loading && !this.error },
        get memberCount() { return this.members.length },
        get isPlural() { return this.members.length !== 1 },
        get canInvite() {
            return this.userRole === 'owner' || this.userRole === 'admin'
        },
        get isInviteOpen() { return this.inviteOpen },
        get isInviting() { return this.inviting },
        get isNotInviting() { return !this.inviting },
        get submitClass() {
            return this.inviting
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },
        get adminChoiceClass() {
            return this.role === 'admin' ? 'border-blue-500 bg-blue-50' : ''
        },
        get viewerChoiceClass() {
            return this.role === 'viewer' ? 'border-blue-500 bg-blue-50' : ''
        },

        openInvite() {
            this.inviteLink = ''
            this.inviteOpen = true
        },
        closeInvite() {
            this.inviteOpen = false
            this.inviteLink = ''
        },

        get hasInviteLink() { return !!this.inviteLink },
        get isLinkCopied() { return this.linkCopied },
        get isLinkNotCopied() { return !this.linkCopied },

        copyInviteLink() {
            navigator.clipboard.writeText(this.inviteLink)
            this.linkCopied = true
            setTimeout(() => { this.linkCopied = false }, 2000)
        },

        async loadMembers() {
            this.loading = true
            this.error = ''
            try {
                // Auth via httponly session_token cookie (SameSite=Lax mitigates CSRF)
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/members`,
                    { credentials: 'same-origin' }
                )
                const data = await response.json()
                if (!response.ok) {
                    this.error = data.message || data.detail || 'Failed to load team members'
                    return
                }
                this.members = data.members
                const me = this.members.find((m) => m.user_email === this.currentUser)
                if (me) this.userRole = me.role
            } catch (error) {
                console.error('Error loading members:', error)
                this.error = 'Network error. Please try again.'
            } finally {
                this.loading = false
            }
        },

        async inviteMember() {
            if (!this.email) {
                this.notify('Please enter an email address', 'error')
                return
            }
            this.inviting = true
            try {
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/members`,
                    {
                        credentials: 'same-origin',
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            email: this.email,
                            role: this.role,
                        }),
                    }
                )
                const data = await response.json()

                if (!response.ok) {
                    this.notify(
                        data.message || data.detail || 'Failed to send invitation',
                        'error'
                    )
                    return
                }

                if (data.invite_url) {
                    // No email went out, so the link has to be shown and kept
                    // on screen. It used to go into a toast that disappeared
                    // after five seconds, taking the only copy with it.
                    this.inviteLink = data.invite_url
                    this.email = ''
                    this.role = 'viewer'
                    await this.loadMembers()
                    return
                }

                this.notify(`Invitation email sent to ${this.email}`)
                this.inviteOpen = false
                this.email = ''
                this.role = 'viewer'
                await this.loadMembers()
            } catch (error) {
                console.error('Error inviting member:', error)
                this.notify('Network error. Please try again.', 'error')
            } finally {
                this.inviting = false
            }
        },

        async removeMember(email) {
            if (!confirm(`Are you sure you want to remove ${email} from the team?`)) {
                return
            }
            try {
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/members/${encodeURIComponent(email)}`,
                    { method: 'DELETE', credentials: 'same-origin' }
                )
                if (!response.ok) {
                    const data = await response.json().catch(() => ({}))
                    this.notify(
                        data.message || data.detail || 'Failed to remove member',
                        'error'
                    )
                    return
                }
                this.notify('Team member removed')
                await this.loadMembers()
            } catch (error) {
                console.error('Error removing member:', error)
                this.notify('Network error. Please try again.', 'error')
            }
        },

        async changeRole(email, newRole) {
            try {
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/members/${encodeURIComponent(email)}/role`,
                    {
                        credentials: 'same-origin',
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ role: newRole }),
                    }
                )
                if (!response.ok) {
                    const data = await response.json().catch(() => ({}))
                    this.notify(
                        data.message || data.detail || 'Failed to change role',
                        'error'
                    )
                    return
                }
                this.notify('Role changed')
                await this.loadMembers()
            } catch (error) {
                console.error('Error changing role:', error)
                this.notify('Network error. Please try again.', 'error')
            }
        },

        notify(message, type) {
            window.dispatchEvent(
                new CustomEvent('toast', { detail: { message, type: type || 'info' } })
            )
        },
    }))

    /** One row of the team table, flattened for the CSP build. */
    Alpine.data('teamMemberRow', () => ({
        // Prefixed for the reason goalRow is: email and role are also data
        // fields on teamPage, and a getter here would swallow any assignment
        // the page makes while a row is in scope. Nothing does that today,
        // which is exactly how the goals version survived until somebody
        // clicked Edit.
        get rowEmail() { return this.member.user_email },
        get initial() { return this.member.user_email.charAt(0).toUpperCase() },
        get isYou() { return this.member.user_email === this.currentUser },
        get rowRole() { return this.member.role },
        get rowStatus() { return this.member.status },
        get invitedAt() {
            return new Date(this.member.invited_at).toLocaleDateString()
        },
        get invitedBy() { return this.member.invited_by },

        get roleBadgeClass() {
            if (this.member.role === 'owner') return 'bg-purple-100 text-purple-800'
            if (this.member.role === 'admin') return 'bg-blue-100 text-blue-800'
            return 'bg-gray-100 text-gray-800'
        },

        get statusBadgeClass() {
            if (this.member.status === 'active') return 'bg-green-100 text-green-800'
            if (this.member.status === 'pending') return 'bg-yellow-100 text-yellow-800'
            return 'bg-red-100 text-red-800'
        },

        get canChangeRole() {
            return this.userRole === 'owner' && this.member.role !== 'owner'
        },

        get canRemove() {
            if (this.member.role === 'owner') return false
            if (this.userRole === 'owner') return true
            return this.userRole === 'admin' && this.member.role === 'viewer'
        },

        toggleRole() {
            const next = this.member.role === 'admin' ? 'viewer' : 'admin'
            this.changeRole(this.member.user_email, next)
        },

        remove() { this.removeMember(this.member.user_email) },
    }))
})

document.addEventListener('alpine:init', () => {

    /**
     * The small "Copy" buttons.
     *
     * Takes the text from the element named in data-copy-from, so the snippet
     * being copied is the snippet on screen and there is one copy of it. The
     * 404 button used to carry the whole snippet a second time inside its
     * click attribute, as a template literal containing a <script> tag that
     * Jinja rendered a nonce into.
     */
    /**
     * The waiting list on the signup page, while hosted registration is closed.
     *
     * Answers the same way whether the address was new or already on the list.
     * A page that said "you are already signed up" would let anyone check
     * whether a given address had used the product, which is a thing this
     * product does not tell people about each other.
     */
    /** Ask before a delete that cannot be undone. */
    Alpine.data('confirmRemove', () => ({
        confirmFirst(event) {
            const address = this.$el.querySelector('input[name="email"]')
            const what = address ? address.value : 'this entry'
            if (!window.confirm(`Remove ${what} from the waiting list?`)) {
                event.preventDefault()
            }
        },
    }))

    Alpine.data('waitlistForm', () => ({
        email: '',
        honeypot: '',
        busy: false,
        done: false,
        message: '',

        get emailModel() { return modelFor(this, 'email') },
        get honeypotModel() { return modelFor(this, 'honeypot') },
        get joined() { return this.done },
        get notJoined() { return !this.done },
        get failed() { return !!this.message },
        get buttonLabel() { return this.busy ? 'Sending\u2026' : 'Tell me when it opens' },

        async join() {
            if (this.busy) return
            this.message = ''
            this.busy = true
            try {
                const response = await fetch('/api/v1/waitlist', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        email: this.email,
                        website: this.honeypot,
                        source: window.location.pathname,
                    }),
                })
                if (response.ok) {
                    this.done = true
                } else if (response.status === 429) {
                    this.message = 'Too many attempts. Try again in a while.'
                } else {
                    const body = await response.json().catch(() => ({}))
                    this.message = body.detail || 'That did not work. Try again.'
                }
            } catch (e) {
                this.message = 'Could not reach the server. Try again.'
            } finally {
                this.busy = false
            }
        },
    }))

    /**
     * The first-visit guide on a website that has never recorded anything.
     *
     * Listens on /ws/live, which the tracking endpoint now feeds, and turns
     * step three over the moment a pageview is recorded. Authenticated by the
     * session cookie the browser sends with the handshake; no credential is
     * put in the URL.
     */
    Alpine.data('firstVisit', () => ({
        arrived: false,
        path: '',
        ws: null,

        init() {
            this.connect()
        },

        connect() {
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
            const id = this.$el.dataset.websiteId
            this.ws = new WebSocket(`${protocol}//${window.location.host}/ws/live/${id}`)
            this.ws.onmessage = (event) => {
                const message = JSON.parse(event.data)
                if (message.type === 'pageview' && !this.arrived) {
                    this.path = (message.data && message.data.path) || '/'
                    this.arrived = true
                }
            }
            // Reconnect while still waiting; once the visit is here there is
            // nothing left to listen for.
            this.ws.onclose = () => {
                if (!this.arrived) setTimeout(() => this.connect(), 3000)
            }
        },

        get isWaiting() { return !this.arrived },
        get hasArrived() { return this.arrived },
        get arrivedPath() { return this.path },
        get stepThreeMark() { return this.arrived ? '✓' : '3' },
        get arrivedNumClass() { return this.arrived ? 'fv-done fv-pop' : '' },

        openDashboard() { window.location.reload() },
    }))

    /**
     * Conversions as they happen, on any page that includes it.
     *
     * Listens on /ws/live for "conversion" messages, which /track-event sends
     * when an event matches a goal, and announces each one as a toast. It also
     * fires a window event, goal-converted, that the goals table uses to make
     * the matching row pulse. No markup of its own.
     */
    Alpine.data('liveConversions', () => ({
        ws: null,
        closed: false,

        init() {
            this.connect()
            window.addEventListener('beforeunload', () => { this.closed = true })
        },

        connect() {
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
            const id = this.$el.dataset.websiteId
            this.ws = new WebSocket(`${protocol}//${window.location.host}/ws/live/${id}`)
            this.ws.onmessage = (event) => {
                const message = JSON.parse(event.data)
                if (message.type !== 'conversion' || !message.data) return
                const name = message.data.goal_name || message.data.event_name
                window.dispatchEvent(new CustomEvent('toast', {
                    detail: { message: `${name} just converted` },
                }))
                window.dispatchEvent(new CustomEvent('goal-converted', {
                    detail: { eventName: message.data.event_name, goalIds: message.data.goal_ids },
                }))
            }
            this.ws.onclose = () => {
                if (!this.closed) setTimeout(() => this.connect(), 5000)
            }
        },
    }))

    Alpine.data('copyButton', () => ({
        copied: false,
        get isCopied() { return this.copied },
        get isNotCopied() { return !this.copied },
        copy() {
            const source = document.getElementById(this.$el.dataset.copyFrom)
            const text = source ? source.textContent : (this.$el.dataset.copy || '')
            navigator.clipboard.writeText(text)
            this.copied = true
            setTimeout(() => { this.copied = false }, 2000)
        },
    }))

    /** Domain verification: the DNS record to add, and checking for it. */
    Alpine.data('domainVerification', () => ({
        verified: false,
        verifying: false,
        instructions: null,
        showInstructions: false,
        copied: false,
        websiteId: '',
        domain: '',

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.domain = this.$el.dataset.domain || ''
            this.verified = this.$el.dataset.verified === 'true'
            this.showInstructions = !this.verified
            if (!this.verified) setTimeout(() => this.fetchInstructions(), 100)
        },

        get isVerifying() { return this.verifying },
        get isNotVerifying() { return !this.verifying },
        get instructionsShown() { return this.showInstructions },
        get instructionsHidden() { return !this.showInstructions },
        get hasInstructions() { return !!this.instructions },
        get hasNoInstructions() { return !this.instructions },
        get showInstructionsPanel() { return this.showInstructions && !this.verified },
        get toggleLabel() {
            return this.showInstructions
                ? 'Hide verification instructions'
                : 'Show verification instructions'
        },
        get recordType() { return this.instructions ? this.instructions.record_type : '' },
        get recordHost() {
            return this.instructions ? this.instructions.dns_record.split('.')[0] : ''
        },
        get recordName() { return this.instructions ? this.instructions.dns_record : '' },
        get recordValue() { return this.instructions ? this.instructions.record_value : '' },
        get bareDomain() {
            return this.domain.replace('https://', '').replace('http://', '')
        },
        get isCopied() { return this.copied },
        get isNotCopied() { return !this.copied },
        get verifyClass() {
            return this.verifying
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-green-600 hover:bg-green-700'
        },

        async toggleInstructions() {
            this.showInstructions = !this.showInstructions
            if (!this.instructions) await this.fetchInstructions()
        },

        copyRecordValue() {
            navigator.clipboard.writeText(this.recordValue)
            this.copied = true
            setTimeout(() => { this.copied = false }, 2000)
        },

        notify(message, type) {
            window.dispatchEvent(
                new CustomEvent('toast', { detail: { message, type: type || 'info' } })
            )
        },

        async fetchInstructions() {
            try {
                // Auth via httponly session_token cookie (SameSite=Lax mitigates CSRF)
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/verification-instructions`,
                    { credentials: 'same-origin' }
                )
                const data = await response.json()
                if (!response.ok) {
                    this.notify(
                        `Failed to load instructions: ${data.message || data.detail || 'unknown error'}`,
                        'error'
                    )
                    return
                }
                this.instructions = data
            } catch (error) {
                console.error('Error fetching instructions:', error)
                this.notify('Failed to load verification instructions.', 'error')
            }
        },

        async verifyDomain() {
            this.verifying = true
            try {
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/verify-domain`,
                    { method: 'POST', credentials: 'same-origin' }
                )
                const data = await response.json()
                if (!response.ok) {
                    this.notify(data.message || data.detail || 'Something went wrong.', 'error')
                    return
                }
                if (!data.verified) {
                    this.notify(`Verification failed: ${data.message}`, 'error')
                    return
                }
                this.verified = true
                this.showInstructions = false
                this.notify(`${data.message} Tracking is now enabled, reloading…`, 'success')
                setTimeout(() => window.location.reload(), 1500)
            } catch (error) {
                console.error('Error verifying domain:', error)
                this.notify('Failed to verify domain. Please try again.', 'error')
            } finally {
                this.verifying = false
            }
        },
    }))

    /** The public share link and its optional password. */
    Alpine.data('publicSharing', () => ({
        isPublic: false,
        publicUrl: '',
        websiteId: '',
        updating: false,
        linkCopied: false,
        passwordEnabled: false,
        password: '',
        savingPassword: false,

        get newPassword() { return modelFor(this, 'password') },

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.isPublic = this.$el.dataset.isPublic === 'true'
            this.publicUrl = this.$el.dataset.publicUrl || ''
            this.passwordEnabled = this.$el.dataset.passwordEnabled === 'true'
        },

        get isShared() { return this.isPublic },
        get isNotShared() { return !this.isPublic },
        get isUpdating() { return this.updating },
        get toggleClass() {
            return this.isPublic
                ? 'bg-green-600 hover:bg-green-700'
                : 'bg-gray-200 hover:bg-gray-300'
        },
        get knobClass() {
            return this.isPublic ? 'translate-x-5' : 'translate-x-0'
        },
        get shareUrl() { return this.publicUrl },
        get isLinkCopied() { return this.linkCopied },
        get isLinkNotCopied() { return !this.linkCopied },
        get hasPassword() { return this.passwordEnabled },
        get hasNoPassword() { return !this.passwordEnabled },
        get isSavingPassword() { return this.savingPassword },
        get isNotSavingPassword() { return !this.savingPassword },
        get passwordPlaceholder() {
            return this.passwordEnabled
                ? 'Enter a new password to replace it'
                : 'At least 10 characters, with a digit'
        },
        get passwordButtonLabel() {
            return this.passwordEnabled ? 'Change' : 'Set password'
        },
        get cannotSavePassword() {
            return this.savingPassword || this.password.length === 0
        },

        notify(message, type) {
            window.dispatchEvent(
                new CustomEvent('toast', { detail: { message, type: type || 'info' } })
            )
        },

        copyPublicLink() {
            navigator.clipboard.writeText(this.publicUrl)
            this.linkCopied = true
            setTimeout(() => { this.linkCopied = false }, 2000)
        },

        async togglePublicAccess() {
            this.updating = true
            try {
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/public-access`,
                    {
                        method: 'PUT',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ is_public: !this.isPublic }),
                    }
                )
                const data = await response.json()
                if (!response.ok) {
                    this.notify(data.detail || 'Something went wrong.', 'error')
                    return
                }
                this.isPublic = data.is_public
                if (data.public_url) this.publicUrl = data.public_url
                this.notify(
                    this.isPublic ? 'Public dashboard enabled' : 'Public dashboard disabled',
                    'success'
                )
            } catch (error) {
                console.error('Error toggling public access:', error)
                this.notify('Failed to update public access. Please try again.', 'error')
            } finally {
                this.updating = false
            }
        },

        async setPassword() {
            this.savingPassword = true
            try {
                const response = await fetch('/api/v1/dashboard-password/set', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        website_id: Number(this.websiteId),
                        password: this.password,
                    }),
                })
                const data = await response.json()
                if (!response.ok) {
                    this.notify(
                        data.message || data.detail || 'Could not set the password.',
                        'error'
                    )
                    return
                }
                this.passwordEnabled = true
                this.password = ''
                this.notify('Password protection enabled', 'success')
            } catch (error) {
                console.error('Error setting dashboard password:', error)
                this.notify('Failed to set the password. Please try again.', 'error')
            } finally {
                this.savingPassword = false
            }
        },

        async removePassword() {
            this.savingPassword = true
            try {
                const response = await fetch('/api/v1/dashboard-password/remove', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ website_id: Number(this.websiteId) }),
                })
                const data = await response.json()
                if (!response.ok) {
                    this.notify(
                        data.message || data.detail || 'Could not remove the password.',
                        'error'
                    )
                    return
                }
                this.passwordEnabled = false
                this.notify('Password protection removed', 'success')
            } catch (error) {
                console.error('Error removing dashboard password:', error)
                this.notify('Failed to remove the password. Please try again.', 'error')
            } finally {
                this.savingPassword = false
            }
        },
    }))

    /** Scheduled email reports. */
    Alpine.data('emailReports', () => ({
        reportsOn: false,
        howOften: 'weekly',
        sendTo: '',
        fallbackRecipient: '',
        whichDay: 1,
        websiteId: '',

        get enabled() { return modelFor(this, 'reportsOn') },
        get frequency() { return modelFor(this, 'howOften') },
        get recipient() { return modelFor(this, 'sendTo') },
        get day() { return modelFor(this, 'whichDay') },
        saving: false,
        showSuccess: false,
        errorMessage: '',

        init() {
            const d = this.$el.dataset
            this.websiteId = d.websiteId
            this.reportsOn = d.enabled === 'true'
            this.howOften = d.frequency || 'weekly'
            this.sendTo = d.recipient || ''
            this.fallbackRecipient = d.fallbackRecipient || ''
            this.whichDay = Number(d.day || 1)
        },

        get isEnabled() { return this.reportsOn },
        get isWeekly() { return this.howOften === 'weekly' },
        get isMonthly() { return this.howOften === 'monthly' },
        get isSaving() { return this.saving },
        get isNotSaving() { return !this.saving },
        get hasError() { return !!this.errorMessage },
        get saved() { return this.showSuccess },
        get saveClass() {
            return this.saving
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },

        get dayOptions() {
            if (this.howOften === 'weekly') {
                return ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday',
                        'Saturday', 'Sunday'].map((label, i) => ({ value: i + 1, label }))
            }
            return Array.from({ length: 31 }, (_, i) => ({
                value: i + 1,
                label: `Day ${i + 1}`,
            }))
        },

        resetDay() { this.whichDay = 1 },

        async saveEmailReports() {
            this.saving = true
            this.errorMessage = ''
            this.showSuccess = false
            try {
                const response = await fetch(
                    `/api/v1/websites/${this.websiteId}/email-reports`,
                    {
                        method: 'PUT',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            enabled: this.reportsOn,
                            frequency: this.howOften,
                            recipient: this.sendTo || this.fallbackRecipient,
                            day: parseInt(this.whichDay, 10),
                        }),
                    }
                )
                const data = await response.json()
                if (!response.ok) {
                    // A refused address comes back as a list of problems,
                    // each with the server's sentence behind pydantic's prefix.
                    const first = Array.isArray(data.details) ? data.details[0] : null
                    const refused = first && first.msg ? first.msg.replace(/^Value error, /, '') : null
                    this.errorMessage = refused || data.detail || 'Failed to save settings'
                    return
                }
                // As stored: one way of writing the list, whatever was typed.
                if (data.email_reports_recipient) this.sendTo = data.email_reports_recipient
                this.showSuccess = true
                setTimeout(() => { this.showSuccess = false }, 3000)
            } catch (error) {
                console.error('Error saving email reports:', error)
                this.errorMessage = 'Network error. Please try again.'
            } finally {
                this.saving = false
            }
        },
    }))

    /** Traffic spike alerts. */
    /**
     * The website's time zone: where a day starts in every statistic.
     * The list comes from the server, which is also what validates the
     * choice; the browser only suggests its own zone when the list has it.
     */
    Alpine.data('siteTimezone', () => ({
        zone: 'UTC',
        browserZone: '',
        websiteId: '',
        saving: false,
        showSuccess: false,
        errorMessage: '',

        get timezone() { return modelFor(this, 'zone') },

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.zone = this.$el.dataset.timezone || 'UTC'
            let guess = ''
            try {
                guess = Intl.DateTimeFormat().resolvedOptions().timeZone || ''
            } catch (error) {
                guess = ''
            }
            const offered = Array.from(this.$el.querySelectorAll('option'))
                .some((option) => option.value === guess)
            this.browserZone = offered ? guess : ''
        },

        get canSuggest() { return !!this.browserZone && this.browserZone !== this.zone },
        get isSaving() { return this.saving },
        get isNotSaving() { return !this.saving },
        get hasError() { return !!this.errorMessage },
        get saved() { return this.showSuccess },
        get saveClass() {
            return this.saving
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },

        useBrowserZone() { this.zone = this.browserZone },

        async saveTimezone() {
            this.saving = true
            this.errorMessage = ''
            this.showSuccess = false
            try {
                const response = await fetch(`/api/v1/websites/${this.websiteId}`, {
                    method: 'PUT',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ timezone: this.zone }),
                })
                const data = await response.json()
                if (!response.ok) {
                    this.errorMessage =
                        data.message || data.detail || 'Failed to save the time zone'
                    return
                }
                this.zone = data.timezone
                this.showSuccess = true
                setTimeout(() => { this.showSuccess = false }, 3000)
            } catch (error) {
                console.error('Error saving time zone:', error)
                this.errorMessage = 'Network error. Please try again.'
            } finally {
                this.saving = false
            }
        },
    }))

    /**
     * Whether traffic from hosting providers is left out of the statistics.
     * One checkbox, saved through the same endpoint as the time zone.
     */
    Alpine.data('hostingTraffic', () => ({
        on: true,
        websiteId: '',
        saving: false,
        showSuccess: false,
        errorMessage: '',

        get excluded() { return modelFor(this, 'on') },

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.on = this.$el.dataset.excluded !== 'false'
        },

        get isSaving() { return this.saving },
        get isNotSaving() { return !this.saving },
        get hasError() { return !!this.errorMessage },
        get saved() { return this.showSuccess },
        get saveClass() {
            return this.saving
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },

        async saveHostingTraffic() {
            this.saving = true
            this.errorMessage = ''
            this.showSuccess = false
            try {
                const response = await fetch(`/api/v1/websites/${this.websiteId}`, {
                    method: 'PUT',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ exclude_datacenter: this.on }),
                })
                const data = await response.json()
                if (!response.ok) {
                    this.errorMessage =
                        data.message || data.detail || 'Failed to save the setting'
                    return
                }
                this.on = data.exclude_datacenter
                this.showSuccess = true
                setTimeout(() => { this.showSuccess = false }, 3000)
            } catch (error) {
                console.error('Error saving the hosting traffic setting:', error)
                this.errorMessage = 'Network error. Please try again.'
            } finally {
                this.saving = false
            }
        },
    }))

    /**
     * API tokens on the settings page: the list, minting one, deleting one.
     *
     * The token itself exists in this component for as long as the page is
     * open and nowhere else. The server keeps a hash.
     */
    Alpine.data('apiTokens', () => ({
        websiteId: '',
        tokens: [],
        loaded: false,
        name: '',
        scope: 'read',
        //: Days until the token stops working, as the select has it; '' never.
        expiry: '',
        saving: false,
        errorMessage: '',
        createdToken: '',
        createdName: '',

        get chosenName() { return modelFor(this, 'name') },
        get chosenScope() { return modelFor(this, 'scope') },
        get chosenExpiry() { return modelFor(this, 'expiry') },

        get hasTokens() { return this.tokens.length > 0 },
        get hasNoTokens() { return this.loaded && this.tokens.length === 0 },
        get hasCreated() { return !!this.createdToken },
        get hasError() { return !!this.errorMessage },
        get isSaving() { return this.saving },
        get isNotSaving() { return !this.saving },
        get saveClass() {
            return this.saving
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.load()
        },

        async load() {
            try {
                const response = await fetch(
                    `/api/v1/analytics/tokens/${this.websiteId}`,
                    { credentials: 'same-origin' },
                )
                if (response.ok) this.tokens = await response.json()
            } catch (error) {
                console.error('Error loading API tokens:', error)
            } finally {
                this.loaded = true
            }
        },

        async create() {
            if (this.saving || !this.name.trim()) return
            this.saving = true
            this.errorMessage = ''
            try {
                const response = await fetch(
                    `/api/v1/analytics/tokens?website_id=${this.websiteId}`,
                    {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            name: this.name.trim(),
                            scope: this.scope,
                            expires_in_days: this.expiry ? Number(this.expiry) : null,
                        }),
                    },
                )
                const data = await response.json()
                if (!response.ok) {
                    this.errorMessage =
                        data.message || data.detail || 'Could not create the token'
                    return
                }
                this.createdToken = data.token
                this.createdName = data.name
                this.name = ''
                await this.load()
            } catch (error) {
                console.error('Error creating an API token:', error)
                this.errorMessage = 'Network error. Please try again.'
            } finally {
                this.saving = false
            }
        },

        async removeToken(id) {
            this.errorMessage = ''
            try {
                const response = await fetch(
                    `/api/v1/analytics/tokens/${id}?website_id=${this.websiteId}`,
                    { method: 'DELETE', credentials: 'same-origin' },
                )
                if (!response.ok) {
                    const data = await response.json()
                    this.errorMessage =
                        data.message || data.detail || 'Could not delete the token'
                    return
                }
                await this.load()
            } catch (error) {
                console.error('Error deleting an API token:', error)
                this.errorMessage = 'Network error. Please try again.'
            }
        },
    }))

    /** One token in the list. Prefixed getters for the reason teamMemberRow's are. */
    Alpine.data('apiTokenRow', () => ({
        asking: false,

        get rowName() { return this.token.name },
        get kindLabel() {
            return this.token.scope === 'events' ? 'Sends events' : 'Reads statistics'
        },
        get kindClass() {
            return this.token.scope === 'events' ? 'is-events' : 'is-read'
        },
        get createdAt() {
            return new Date(this.token.created_at).toLocaleDateString()
        },
        get lastUsed() {
            return this.token.last_used_at
                ? 'last used ' + new Date(this.token.last_used_at).toLocaleDateString()
                : 'never used'
        },
        // When it stops working (#212), or that it has.
        get hasExpiry() { return !!this.token.expires_at },
        get isExpired() { return this.hasExpiry && new Date(this.token.expires_at) <= new Date() },
        get expiryLabel() {
            if (!this.hasExpiry) return ''
            const day = new Date(this.token.expires_at).toLocaleDateString()
            return this.isExpired ? ` · expired ${day}` : ` · stops working ${day}`
        },
        get expiryClass() { return this.isExpired ? 'text-red-700 font-medium' : '' },
        get isAsking() { return this.asking },
        get isNotAsking() { return !this.asking },

        ask() { this.asking = true },
        keep() { this.asking = false },
        confirmDelete() {
            this.asking = false
            this.removeToken(this.token.id)
        },
    }))

    /** The website's blocking rules (#221): a list, and a form to add one. */
    const BLOCK_KINDS = {
        ip: {
            label: 'IP address',
            field: 'Address or range',
            placeholder: '203.0.113.7 or 203.0.113.0/24',
            help: 'One address, or a range in CIDR form. For your own visits: the address your office or home connection has.',
        },
        country: {
            label: 'Country',
            field: 'Two-letter country code',
            placeholder: 'SE',
            help: 'The two-letter code, like SE, US or DE. Every visit from that country is left out.',
        },
        path: {
            label: 'Page',
            field: 'Page',
            placeholder: '/admin/*',
            help: 'A path, where * stands for anything: /admin/* is every page under /admin. Compared without the query string.',
        },
        referrer: {
            label: 'Referrer',
            field: 'Referring site',
            placeholder: 'spam.example',
            help: 'A site that sends you traffic you do not want counted. Its subdomains are left out too.',
        },
        hostname: {
            label: 'Hostname',
            field: 'Hostname',
            placeholder: 'staging.example.com',
            help: 'A host your tracker also runs on, like a staging or preview site. Exactly this host, not its subdomains.',
        },
    }

    Alpine.data('blockRules', () => ({
        websiteId: '',
        ownAddress: '',
        rules: [],
        loaded: false,
        kind: 'ip',
        value: '',
        //: Also leave out the matching rows already stored (#221).
        history: false,
        saving: false,
        errorMessage: '',

        get chosenKind() { return modelFor(this, 'kind') },
        get chosenValue() { return modelFor(this, 'value') },
        get chosenHistory() { return modelFor(this, 'history') },
        // An address is never stored, so there is nothing earlier to leave out.
        get canApplyToHistory() { return this.kind !== 'ip' },

        get hasRules() { return this.rules.length > 0 },
        get hasNoRules() { return this.loaded && this.rules.length === 0 },
        get hasError() { return !!this.errorMessage },
        get isSaving() { return this.saving },
        get isNotSaving() { return !this.saving },
        get saveClass() {
            return this.saving
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },
        get valueLabel() { return BLOCK_KINDS[this.kind].field },
        get valuePlaceholder() { return BLOCK_KINDS[this.kind].placeholder },
        get kindHelp() { return BLOCK_KINDS[this.kind].help },
        get canUseOwnAddress() {
            return this.kind === 'ip' && !!this.ownAddress
                && !this.rules.some((rule) => rule.kind === 'ip' && rule.value === this.ownAddress)
        },

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.ownAddress = this.$el.dataset.ownAddress || ''
            this.load()
        },

        useOwnAddress() { this.value = this.ownAddress },

        async load() {
            try {
                const response = await fetch(
                    `/api/v1/block-rules?website_id=${this.websiteId}`,
                    { credentials: 'same-origin' },
                )
                if (response.ok) this.rules = await response.json()
            } catch (error) {
                console.error('Error loading blocking rules:', error)
            } finally {
                this.loaded = true
            }
        },

        async create() {
            if (this.saving || !this.value.trim()) return
            this.saving = true
            this.errorMessage = ''
            try {
                const response = await fetch(
                    `/api/v1/block-rules?website_id=${this.websiteId}`,
                    {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            kind: this.kind,
                            value: this.value.trim(),
                            apply_to_history: this.canApplyToHistory && !!this.history,
                        }),
                    },
                )
                const data = await response.json()
                if (!response.ok) {
                    // A refused value comes back as a validation error whose
                    // message is a sentence written for this form.
                    const first = data.details && data.details[0] && data.details[0].msg
                    this.errorMessage = first
                        ? first.replace(/^Value error, /, '')
                        : (data.message || data.detail || 'Could not add the rule')
                    return
                }
                this.value = ''
                this.history = false
                await this.load()
            } catch (error) {
                console.error('Error adding a blocking rule:', error)
                this.errorMessage = 'Network error. Please try again.'
            } finally {
                this.saving = false
            }
        },

        async removeRule(id) {
            this.errorMessage = ''
            try {
                const response = await fetch(
                    `/api/v1/block-rules/${id}?website_id=${this.websiteId}`,
                    { method: 'DELETE', credentials: 'same-origin' },
                )
                if (!response.ok) {
                    const data = await response.json()
                    this.errorMessage =
                        data.message || data.detail || 'Could not delete the rule'
                    return
                }
                await this.load()
            } catch (error) {
                console.error('Error deleting a blocking rule:', error)
                this.errorMessage = 'Network error. Please try again.'
            }
        },
    }))

    /** One rule in the list. Prefixed getters for the reason teamMemberRow's are. */
    Alpine.data('blockRuleRow', () => ({
        asking: false,

        get kindLabel() { return (BLOCK_KINDS[this.rule.kind] || {}).label || this.rule.kind },
        get rowValue() { return this.rule.label || this.rule.value },
        // Whether the rule has ever done anything, which is the only way to
        // know it was typed right.
        get rowActivity() {
            const earlier = this.rule.history_labelled
                ? ' · ' + this.rule.history_labelled.toLocaleString('en-US') + ' earlier pageviews left out'
                : ''
            const since = 'Since ' + new Date(this.rule.created_at).toLocaleDateString()
            if (!this.rule.hits) return since + ' · nothing turned away yet' + earlier
            return since + ' · ' + this.rule.hits.toLocaleString('en-US')
                + (this.rule.hits === 1 ? ' request' : ' requests') + ' turned away, last '
                + new Date(this.rule.last_hit_at).toLocaleDateString() + earlier
        },
        get deleteWarning() {
            return this.rule.history_labelled
                ? 'That traffic is counted again from now on, and the earlier pageviews it left out count again.'
                : 'That traffic is counted again from now on.'
        },
        get isAsking() { return this.asking },
        get isNotAsking() { return !this.asking },

        ask() { this.asking = true },
        keep() { this.asking = false },
        confirmDelete() {
            this.asking = false
            this.removeRule(this.rule.id)
        },
    }))

    Alpine.data('trafficAlerts', () => ({
        alertsOn: false,
        spikeThreshold: 2.0,
        websiteId: '',

        dropOn: true,
        goalQuietOn: true,
        anomalyOn: false,
        webhookUrl: '',
        testing: false,
        testResult: '',
        testDelivered: false,

        get enabled() { return modelFor(this, 'alertsOn') },
        get threshold() { return modelFor(this, 'spikeThreshold') },
        get dropEnabled() { return modelFor(this, 'dropOn') },
        get goalQuietEnabled() { return modelFor(this, 'goalQuietOn') },
        get anomalyEnabled() { return modelFor(this, 'anomalyOn') },
        get webhook() { return modelFor(this, 'webhookUrl') },
        saving: false,
        showSuccess: false,
        errorMessage: '',

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.alertsOn = this.$el.dataset.enabled === 'true'
            this.spikeThreshold = Number(this.$el.dataset.threshold || 2.0)
            this.dropOn = this.$el.dataset.drop !== 'false'
            this.goalQuietOn = this.$el.dataset.goalQuiet !== 'false'
            this.anomalyOn = this.$el.dataset.anomaly === 'true'
            this.webhookUrl = this.$el.dataset.webhook || ''
        },

        get isTesting() { return this.testing },
        get isNotTesting() { return !this.testing },
        get cannotTest() { return this.testing || !this.webhookUrl.trim() },
        get hasTestResult() { return !!this.testResult },
        get testClass() { return this.testDelivered ? 'text-green-700' : 'text-red-700' },

        /** A refused address comes back as a validation error whose message
         *  is a sentence written for this form. */
        refusal(data, fallback) {
            const first = data.details && data.details[0] && data.details[0].msg
            return first
                ? first.replace(/^Value error, /, '')
                : (data.message || data.detail || fallback)
        },

        async testWebhook() {
            if (this.cannotTest) return
            this.testing = true
            this.testResult = ''
            try {
                const response = await fetch(
                    `/api/v1/analytics/alerts/${this.websiteId}/test-webhook`,
                    {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ webhook_url: this.webhookUrl.trim() }),
                    }
                )
                const data = await response.json()
                this.testDelivered = response.ok && !!data.delivered
                this.testResult = response.ok
                    ? data.detail
                    : this.refusal(data, 'Could not send the test')
            } catch (error) {
                console.error('Error testing the webhook:', error)
                this.testDelivered = false
                this.testResult = 'Network error. Please try again.'
            } finally {
                this.testing = false
            }
        },

        get isEnabled() { return this.alertsOn },
        get isSaving() { return this.saving },
        get isNotSaving() { return !this.saving },
        get hasError() { return !!this.errorMessage },
        get saved() { return this.showSuccess },
        get percentLabel() { return `${Math.round(this.spikeThreshold * 100)}%` },
        get saveClass() {
            return this.saving
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },

        async saveAlerts() {
            this.saving = true
            this.errorMessage = ''
            this.showSuccess = false
            try {
                const response = await fetch(
                    `/api/v1/analytics/alerts/${this.websiteId}`,
                    {
                        method: 'PUT',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            spike_threshold: parseFloat(this.spikeThreshold),
                            email_enabled: this.alertsOn,
                            drop_enabled: this.dropOn,
                            goal_quiet_enabled: this.goalQuietOn,
                            anomaly_enabled: this.anomalyOn,
                            webhook_url: this.webhookUrl.trim(),
                        }),
                    }
                )
                const data = await response.json()
                if (!response.ok) {
                    this.errorMessage = this.refusal(data, 'Failed to save alert settings')
                    return
                }
                this.showSuccess = true
                setTimeout(() => { this.showSuccess = false }, 3000)
            } catch (error) {
                console.error('Error saving traffic alerts:', error)
                this.errorMessage = 'Network error. Please try again.'
            } finally {
                this.saving = false
            }
        },
    }))

    /** One <option> in the report-day select, flattened for the x-for. */
    Alpine.data('dayOption', () => ({
        get value() { return this.option.value },
        get label() { return this.option.label },
    }))

    /** Deleting a website, gated on typing its name. */
    Alpine.data('deleteWebsite', () => ({
        open: false,
        typedName: '',

        get confirmName() { return modelFor(this, 'typedName') },
        deleting: false,
        error: null,
        expectedName: '',
        websiteId: '',

        init() {
            this.websiteId = this.$el.dataset.websiteId
            const el = document.getElementById('delete-confirm-data')
            this.expectedName = el ? JSON.parse(el.textContent).name : ''
        },

        get isOpen() { return this.open },
        get hasError() { return !!this.error },
        get canDelete() { return this.typedName === this.expectedName },
        get cannotDelete() { return !this.canDelete || this.deleting },
        get deleteLabel() { return this.deleting ? 'Deleting…' : 'Delete website' },
        get deleteClass() {
            return this.canDelete && !this.deleting
                ? 'bg-red-600 hover:bg-red-700'
                : 'bg-red-300 cursor-not-allowed'
        },

        openModal() {
            this.typedName = ''
            this.error = null
            this.open = true
        },
        closeModal() { this.open = false },

        async deleteWebsite() {
            if (!this.canDelete) return
            this.deleting = true
            this.error = null
            try {
                const response = await fetch(`/api/v1/websites/${this.websiteId}`, {
                    method: 'DELETE',
                    credentials: 'same-origin',
                })
                if (response.ok) {
                    window.location.href = '/dashboard'
                    return
                }
                const data = await response.json().catch(() => ({}))
                this.error = data.detail || data.message || 'Failed to delete website.'
            } catch (error) {
                console.error('Error deleting website:', error)
                this.error = 'Failed to delete website. Please try again.'
            } finally {
                this.deleting = false
            }
        },
    }))
})

document.addEventListener('alpine:init', () => {

    /**
     * The live debug console: a websocket feed of events as they arrive.
     *
     * The website id used to be rendered by Jinja into the websocket URL
     * inside an inline <script>. It is a data attribute now, which is what the
     * CSP build needs and also removes one more place where a template value
     * was interpolated into JavaScript.
     */
    Alpine.data('debugConsole', () => ({
        ws: null,
        events: [],
        paused: false,
        selectedEvent: null,
        connected: false,
        websiteId: '',

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.connectWebSocket()
        },

        get connectionLabel() { return this.connected ? 'Connected' : 'Disconnected' },
        get connectionClass() {
            return this.connected
                ? 'bg-green-500 animate-pulse'
                : 'bg-red-500'
        },
        get pauseLabel() { return this.paused ? ' Resume' : ' Pause' },
        get pauseIconClass() { return this.paused ? 'fa-play' : 'fa-pause' },
        get eventCount() { return this.events.length },
        get isEmpty() { return this.events.length === 0 },
        get hasSelection() { return !!this.selectedEvent },
        get selectedJson() {
            return this.selectedEvent
                ? JSON.stringify(this.selectedEvent, null, 2)
                : ''
        },

        connectWebSocket() {
            const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
            // No credential in the URL: the backend authenticates this
            // same-origin connection via the session cookie sent automatically
            // during the WS handshake (see debug_websocket_endpoint in
            // routers/websocket.py). The public tracking_code was never read
            // by the backend for auth and must not be: it is embedded in every
            // customer page.
            const wsUrl = `${protocol}//${window.location.host}/ws/debug/${this.websiteId}`

            this.ws = new WebSocket(wsUrl)

            this.ws.onopen = () => { this.connected = true }

            this.ws.onmessage = (event) => {
                const message = JSON.parse(event.data)
                if (message.type === 'debug_event' && !this.paused) {
                    this.events.unshift(message.data)
                    if (this.events.length > 100) {
                        this.events = this.events.slice(0, 100)
                    }
                }
            }

            this.ws.onclose = () => {
                this.connected = false
                setTimeout(() => this.connectWebSocket(), 3000)
            }

            this.ws.onerror = (error) => console.error('WebSocket error:', error)
        },

        clearEvents() { this.events = [] },
        togglePause() { this.paused = !this.paused },
        closeDetails() { this.selectedEvent = null },
    }))

    /** One row of the debug feed. */
    Alpine.data('debugEventRow', () => ({
        get time() { return new Date(this.event.timestamp).toLocaleTimeString() },
        get eventType() {
            const name = this.event.metadata && this.event.metadata.event_name
            return name ? `${this.event.event_type}: ${name}` : this.event.event_type
        },
        // What happened to the request. The tracking endpoints send this for
        // real traffic; test pings from this page say "test".
        get outcomeLabel() { return this.event.outcome || 'test' },
        get outcomeClass() {
            return {
                recorded: 'bg-green-100 text-green-800',
                skipped: 'bg-yellow-100 text-yellow-800',
                refused: 'bg-red-100 text-red-800',
            }[this.event.outcome] || 'bg-gray-100 text-gray-700'
        },
        get outcomeDetail() { return this.event.detail || '' },
        get path() { return this.event.path },
        get ip() {
            return (this.event.metadata && this.event.metadata.ip) || 'N/A'
        },
        get device() {
            // Test pings carry a device; real traffic carries the browser
            // family summary, which says the same and more.
            const m = this.event.metadata || {}
            return m.device || m.user_agent || 'N/A'
        },
        get isBot() {
            return !!(this.event.validation && this.event.validation.is_bot)
        },
        get isNotBot() { return !this.isBot },
        showDetails() { this.selectedEvent = this.event },
    }))
})

document.addEventListener('alpine:init', () => {

    /**
     * The funnels page.
     *
     * Every card draws its funnel from funnelStats, loaded for all funnels at
     * once and again when the period changes. There used to be a stats modal
     * behind a View Stats button; the card shows what it showed.
     */
    Alpine.data('funnelsPage', () => ({
        funnels: [],
        funnelStats: {},
        createOpen: false,
        deleteOpen: false,
        deletingFunnel: null,
        funnelName: '',
        ordered: false,
        steps: [],
        loading: false,
        error: null,
        days: 30,

        get formName() { return modelFor(this, 'funnelName') },
        get formOrdered() { return modelFor(this, 'ordered') },

        init() {
            const el = document.getElementById('funnels-data')
            this.funnels = el ? JSON.parse(el.textContent) : []
            this.resetForm()
            this.loadAllFunnelStats()
        },

        get hasFunnels() { return this.funnels.length > 0 },
        get hasNoFunnels() { return this.funnels.length === 0 },
        get isCreateOpen() { return this.createOpen },
        get createModalClass() { return this.createOpen ? '' : 'hidden' },
        get isDeleteOpen() { return this.deleteOpen },
        get isLoading() { return this.loading },
        get isNotLoading() { return !this.loading },
        get hasError() { return !!this.error },
        get canRemoveStep() { return this.steps.length > 2 },
        get createClass() {
            return this.loading
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },
        get deleteClass() {
            return this.loading
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-red-600 hover:bg-red-700'
        },
        get deletingFunnelName() {
            return this.deletingFunnel ? this.deletingFunnel.name : ''
        },

        resetForm() {
            this.funnelName = ''
            this.ordered = false
            this.steps = [
                { step: 1, name: '', path: '', event: '', kind: 'page' },
                { step: 2, name: '', path: '', event: '', kind: 'page' },
            ]
            this.error = null
        },

        /**
         * Opens the dialog without clearing it.
         *
         * Clearing on open looks equivalent and is not: if the click handler
         * runs late, which it does while Alpine is still starting on a slow
         * load, the reset lands after the first characters have been typed
         * and wipes them. The form then submits empty, the browser's own
         * validation blocks it, and nothing reaches the server. That is what
         * "the modal re-renders with empty fields" was.
         *
         * Clearing on close does the same job with no such window.
         */
        openCreate() {
            this.createOpen = true
            this.focusName()
        },

        /**
         * Moves focus into the dialog once it is showing.
         *
         * Left on the button that opened it, focus turned the first space
         * typed into a second click on that button. For a goal being edited
         * that click re-ran openEdit and put the old values back over what
         * had been typed.
         *
         * A microtask rather than $nextTick. The dialog's class is applied by
         * Alpine's own microtask, queued when createOpen was set, so this one
         * runs straight after it, with the field visible. $nextTick waits for
         * a timeout on top, and a key pressed in between went to the button:
         * "Order placed" saved as "rder placed". $nextTick stays as the
         * fallback for the case the field was not yet focusable.
         */
        focusName() {
            const focus = () => {
                const field = this.$refs.goalName
                if (!field) return false
                field.focus()
                return document.activeElement === field
            }
            queueMicrotask(() => { if (!focus()) this.$nextTick(focus) })
        },
        closeCreate() {
            this.createOpen = false
            this.resetForm()
        },
        closeDelete() {
            this.deleteOpen = false
            this.deletingFunnel = null
        },

        addStep() {
            if (this.steps.length >= 10) return
            this.steps.push({ step: this.steps.length + 1, name: '', path: '', event: '', kind: 'page' })
        },

        removeStepAt(index) {
            if (this.steps.length <= 2) return
            this.steps.splice(index, 1)
            this.steps.forEach((step, i) => { step.step = i + 1 })
        },

        openDelete(funnel) {
            this.deletingFunnel = funnel
            this.deleteOpen = true
        },

        notify(message, type) {
            window.dispatchEvent(
                new CustomEvent('toast', { detail: { message, type: type || 'info' } })
            )
        },

        /** The period switch above the cards: every funnel, reloaded. */
        setDays() {
            this.days = Number(this.$el.dataset.days)
            this.loadAllFunnelStats()
        },
        get daysPressed() { return String(Number(this.$el.dataset.days) === this.days) },

        async loadAllFunnelStats() {
            await Promise.all(this.funnels.map((funnel) => this.loadFunnelStats(funnel.id)))
        },

        async loadFunnelStats(funnelId) {
            try {
                const response = await fetch(
                    `/api/v1/funnels/${funnelId}/stats?days=${this.days}`,
                    { credentials: 'same-origin' }
                )
                if (response.ok) {
                    this.funnelStats[funnelId] = await response.json()
                }
            } catch (error) {
                console.error('Error loading funnel stats:', error)
            }
        },

        async saveFunnel() {
            this.loading = true
            this.error = null
            try {
                const response = await fetch(
                    `/api/v1/funnels?website_id=${window.WEBSITE_ID}`,
                    {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        // A page step sends its path and an event step its
                        // event's name, nothing else.
                        body: JSON.stringify({
                            name: this.funnelName,
                            ordered: !!this.ordered,
                            steps: this.steps.map((s) => (s.kind === 'event'
                                ? { step: s.step, name: s.name, event: s.event.trim() }
                                : { step: s.step, name: s.name, path: s.path.trim() })),
                        }),
                    }
                )
                const data = await response.json()
                if (!response.ok) {
                    // A refused step comes back as a validation error whose
                    // message is a sentence written for this form.
                    const first = Array.isArray(data.details) ? data.details[0] : null
                    const refused = first && first.msg ? first.msg.replace(/^Value error, /, '') : null
                    this.error = refused || (typeof data.detail === 'string' && data.detail)
                        || data.message || 'Failed to create funnel'
                    return
                }
                this.funnels.unshift(data)
                this.createOpen = false
                this.resetForm()
                await this.loadFunnelStats(data.id)
                this.notify('Funnel created successfully')
            } catch (error) {
                console.error('Error creating funnel:', error)
                this.error = 'Failed to create funnel. Please try again.'
            } finally {
                this.loading = false
            }
        },

        async deleteFunnel() {
            this.loading = true
            const funnel = this.deletingFunnel
            try {
                const response = await fetch(`/api/v1/funnels/${funnel.id}`, {
                    method: 'DELETE',
                    credentials: 'same-origin',
                })
                if (!response.ok) {
                    const data = await response.json().catch(() => ({}))
                    this.notify(
                        `Failed to delete funnel: ${data.detail || 'unknown error'}`,
                        'error'
                    )
                    return
                }
                this.funnels = this.funnels.filter((f) => f.id !== funnel.id)
                delete this.funnelStats[funnel.id]
                this.closeDelete()
                this.notify('Funnel deleted successfully')
            } catch (error) {
                console.error('Error deleting funnel:', error)
                this.notify('Failed to delete funnel. Please try again.', 'error')
            } finally {
                this.loading = false
            }
        },
    }))

    /** One funnel card in the list. */
    Alpine.data('funnelCard', () => ({
        get stats() { return this.funnelStats[this.funnel.id] || null },
        get name() { return this.funnel.name },
        get stepCount() { return this.funnel.steps.length },
        get isOrdered() { return !!this.funnel.ordered },
        // The finish rate in the period before, beside this one's.
        get hasPrevious() {
            return !!(this.stats && this.stats.previous && this.stats.previous.total_visitors)
        },
        get previousLabel() {
            if (!this.hasPrevious) return ''
            return `${this.stats.previous.conversion_rate.toFixed(1)}% the ${this.days} days before`
        },
        // What the ones who finished spent (#209), when they ordered.
        get hasRevenue() { return !!(this.stats && this.stats.revenue) },
        get revenueAmount() {
            if (!this.hasRevenue) return ''
            const r = this.stats.revenue
            return `${r.revenue.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${r.currency}`
        },
        get revenueOrders() {
            if (!this.hasRevenue) return ''
            const n = this.stats.revenue.orders
            return `from ${n.toLocaleString('en-US')} order${n === 1 ? '' : 's'} by those who finished`
        },
        get previousClass() {
            if (!this.hasPrevious || !this.stats.steps.length) return ''
            const now = this.stats.steps[this.stats.steps.length - 1].conversion_rate
            const before = this.stats.previous.conversion_rate
            return now > before ? 'is-up' : (now < before ? 'is-down' : '')
        },
        get createdAt() {
            return new Date(this.funnel.created_at).toLocaleDateString()
        },
        get conversionRate() {
            const steps = this.stats && this.stats.steps
            if (!steps || steps.length === 0) return '0%'
            return `${steps[steps.length - 1].conversion_rate.toFixed(1)}%`
        },
        get totalVisitors() {
            return this.stats ? this.stats.total_visitors.toLocaleString('en-US') : '0'
        },
        /**
         * Each step with what its row needs, including what was lost since
         * the step before, so the template never looks sideways in the
         * array. Before the stats arrive the steps show with empty bars.
         */
        get funnelSteps() {
            const counted = (this.stats && this.stats.steps) || []
            return this.funnel.steps.map((step, index) => {
                const here = counted[index]
                const before = counted[index - 1]
                const lost = here && before && before.visitors
                    ? Math.round((1 - here.visitors / before.visitors) * 100)
                    : null
                return {
                    number: step.step,
                    name: step.name,
                    path: step.event ? `event ${step.event}` : (step.path || step.event_name || ''),
                    visitors: here ? here.visitors.toLocaleString('en-US') : '–',
                    rate: here ? `${here.conversion_rate.toFixed(0)}%` : '',
                    pct: here ? here.conversion_rate : 0,
                    dropOff: lost === null ? '' : `↓ ${lost}% dropped out`,
                    isFirst: index === 0,
                }
            })
        },
        confirmDelete() { this.openDelete(this.funnel) },
    }))

    /** One step on a funnel card: its bar, and the drop-off above it. */
    Alpine.data('funnelCardStep', () => ({
        get number() { return this.entry.number },
        get name() { return this.entry.name },
        get path() { return this.entry.path },
        get visitors() { return this.entry.visitors },
        get rate() { return this.entry.rate },
        // An object, not a string: Alpine sets a string style with
        // setAttribute, which style-src 'self' blocks. The object form goes
        // through CSSOM .style.setProperty, which CSP does not gate.
        get barStyle() { return { width: `${Math.min(100, this.entry.pct)}%` } },
        get dropOff() { return this.entry.dropOff },
        get showsDropOff() { return !this.entry.isFirst && !!this.entry.dropOff },
    }))

    /** One step row in the create form, with its two editable fields. */
    Alpine.data('funnelFormStep', () => ({
        get label() { return `Step ${this.step.step}` },
        get stepName() { return modelFor(this.step, 'name') },
        get stepPath() { return modelFor(this.step, 'path') },
        get stepEvent() { return modelFor(this.step, 'event') },
        get isPage() { return this.step.kind !== 'event' },
        get isEvent() { return this.step.kind === 'event' },
        get targetLabel() { return this.isEvent ? 'Event name' : 'Page' },
        get pageClass() { return this.isPage ? 'is-on' : '' },
        get eventClass() { return this.isEvent ? 'is-on' : '' },
        get pagePressed() { return String(this.isPage) },
        get eventPressed() { return String(this.isEvent) },
        choosePage() { this.step.kind = 'page' },
        chooseEvent() { this.step.kind = 'event' },
        remove() { this.removeStepAt(this.index) },
    }))

})

document.addEventListener('alpine:init', () => {

    /**
     * The website dashboard's page state: date range, comparison, filters.
     *
     * Filter chips used to call applyFilter('country', value) with arguments.
     * The chip now carries the filter name in a data attribute, which is both
     * what the CSP build needs and a little safer: the value no longer travels
     * through a JavaScript string literal rendered by Jinja.
     *
     * A filter is kept under the query parameter it is written as:
     * filters.country for "country is", filters.page__contains for "page
     * contains". Which parameters exist, and which conditions a dimension
     * takes, comes from the server in the page state (filter_keys,
     * filter_suffixes, filter_operators): the list lives in
     * app/services/filters.py, and a second one here would be the one that
     * is forgotten when a dimension is added.
     */
    Alpine.data('websitePage', () => composed(breakdownTabs(), {
        state: {
            range: '7d', compare: '', filters: {},
            filter_keys: [], filter_suffixes: {}, filter_operators: {},
        },
        // '' for no comparison, 'previous' or 'year'.
        compareMode: '',
        // The two date fields of a custom range, as YYYY-MM-DD.
        customFrom: '',
        customTo: '',
        dropdownOpen: false,

        get compareChoice() { return modelFor(this, 'compareMode') },
        get customStart() { return modelFor(this, 'customFrom') },
        get customEnd() { return modelFor(this, 'customTo') },

        init() {
            const el = document.getElementById('page-state-data')
            if (el) this.state = JSON.parse(el.textContent)
            this.compareMode = this.state.compare || ''
            // Start the fields on the days being shown, so that narrowing a
            // preset is two small edits and not two dates typed from nothing.
            this.customFrom = this.state.start_date || ''
            this.customTo = this.state.end_date || ''
            this.restoreTabs()
        },

        get range() { return this.state.range },
        set range(value) { this.state.range = value },
        get filters() { return this.state.filters },
        get properties() { return this.state.filters.properties || {} },
        get filterKeys() { return this.state.filter_keys || [] },

        get propertyChips() {
            return Object.keys(this.properties).map((key) => ({
                key,
                value: this.properties[key],
            }))
        },

        // Named by the server, which is what resolved the range: it knows
        // the website's time zone and what "custom" came out as.
        get rangeText() { return this.state.range_label || 'Last 7 days' },

        /** Today in the website's time zone: the last day that can be picked. */
        get today() { return this.state.today || '' },
        get customIncomplete() { return !this.customFrom || !this.customTo },
        get customApplyClass() {
            return this.customIncomplete
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },

        get isDropdownOpen() { return this.dropdownOpen },
        toggleDropdown() { this.dropdownOpen = !this.dropdownOpen },
        closeDropdown() { this.dropdownOpen = false },

        /** aria-pressed for a quick range button; .seg styles the pressed one. */
        get rangePressed() {
            return this.$el.dataset.value === this.range ? 'true' : 'false'
        },

        /** Whether any filter is active at all, for the filter bar. */
        get hasFilters() {
            const f = this.filters
            return this.filterKeys.some((key) => f[key]) ||
                Object.keys(this.properties).length > 0
        },

        /**
         * Applies a filter whose name and value are on the clicked element.
         *
         * Used by the server-rendered country, device and browser lists. The
         * value used to be rendered by Jinja into a JavaScript string literal
         * inside the attribute, so a country name containing an apostrophe
         * ended the string.
         */
        applyFilterFromData(event) {
            const el = event.currentTarget
            const name = el.dataset.filter
            this.filters[name] = el.dataset.value !== undefined
                ? el.dataset.value
                : el.dataset[name]
            this.updateDashboard()
        },

        /** Highlights a server-rendered row when its filter is the active one. */
        get serverRowClass() {
            const el = this.$el
            const name = el.dataset.filter
            const value = el.dataset.value !== undefined
                ? el.dataset.value
                : el.dataset[name]
            return this.filters[name] === value ? 'is-active' : ''
        },

        chooseRange(event) {
            this.range = event.currentTarget.dataset.value
            this.dropdownOpen = false
            this.updateDashboard()
        },

        applyCustomRange() {
            if (this.customIncomplete) return
            this.range = 'custom'
            this.dropdownOpen = false
            this.updateDashboard()
        },

        /** Clears the filter named in the button's data-filter. */
        removeFilter(event) {
            this.filters[event.currentTarget.dataset.filter] = ''
            this.updateDashboard()
        },

        /**
         * Sets a filter typed into the filter dialog: a dimension, one of
         * the conditions it takes, and a value.
         */
        applyTypedFilter(dimension, operator, value) {
            const suffix = (this.state.filter_suffixes || {})[operator]
            if (suffix === undefined) return
            this.filters[dimension + suffix] = value
            this.updateDashboard()
        },

        /** The conditions a dimension takes; a custom property only "is". */
        operatorsFor(dimension) {
            return (this.state.filter_operators || {})[dimension] || ['is']
        },

        applyPropertyFilter(key, value) {
            if (!this.state.filters.properties) this.state.filters.properties = {}
            this.state.filters.properties[key] = value
            this.updateDashboard()
        },

        removePropertyFilter(key) {
            delete this.state.filters.properties[key]
            // Replace the object so Alpine sees the change.
            this.state.filters.properties = { ...this.state.filters.properties }
            this.updateDashboard()
        },

        clearAllFilters() {
            const f = this.state.filters
            for (const key of this.filterKeys) f[key] = ''
            f.properties = {}
            this.updateDashboard()
        },

        updateDashboard() {
            const url = new URL(window.location.href)
            url.searchParams.set('range', this.range)
            if (this.range === 'custom') {
                // YYYY-MM-DD sorts as text, so the earlier date goes first
                // whichever field it was typed into.
                const days = [this.customFrom, this.customTo].sort()
                url.searchParams.set('start_date', days[0])
                url.searchParams.set('end_date', days[1])
            } else {
                url.searchParams.delete('start_date')
                url.searchParams.delete('end_date')
            }
            if (this.compareMode) url.searchParams.set('compare', this.compareMode)
            else url.searchParams.delete('compare')

            for (const key of this.filterKeys) {
                const value = this.filters[key]
                if (value) url.searchParams.set(key, value)
                else url.searchParams.delete(key)
            }

            if (Object.keys(this.properties).length > 0) {
                url.searchParams.set('properties', JSON.stringify(this.properties))
            } else {
                url.searchParams.delete('properties')
            }

            // Without a filter, a website with a default view would open on
            // it again; view=all says the filters were taken off on purpose.
            if (this.state.has_default_view && !this.hasFilters) url.searchParams.set('view', 'all')
            else url.searchParams.delete('view')

            window.location.href = url.toString()
        },
    }))

    /**
     * The notes under the main graph: the list, and for owner and admin the
     * form that adds, changes and removes them.
     *
     * Lives inside websitePage, and Alpine merges the two scopes, so every
     * name here starts with "note": websitePage already has a `today`, a
     * `range` and a `state`, and a name shared with it would be read from
     * the wrong one (see goalRow for what that cost once).
     *
     * The list is the notes in the period shown. The graph is told about
     * every change through setChartAnnotations (dashboard.js), which is what
     * draws the markers; nothing here touches the chart.
     */
    Alpine.data('chartNotes', () => ({
        notes: [],
        noteSiteId: null,
        // The first and last day the graph shows, as YYYY-MM-DD.
        noteFirstDay: '',
        noteLastDay: '',
        noteFormOpen: false,
        // The note being changed, or null while adding one.
        noteEditing: null,
        // The id of the note being asked about, or null.
        noteDeletingId: null,
        noteDay: '',
        noteText: '',
        noteBusy: false,
        noteError: null,

        // x-model targets. See modelFor.
        get noteDayField() { return modelFor(this, 'noteDay') },
        get noteTextField() { return modelFor(this, 'noteText') },

        init() {
            const el = document.getElementById('chart-notes-data')
            const data = el ? JSON.parse(el.textContent) : {}
            this.notes = data.notes || []
            this.noteSiteId = data.website_id
            this.noteFirstDay = data.first_day || ''
            this.noteLastDay = data.last_day || ''
            this.noteDay = this.noteLastDay
            this.noteDraw()
        },

        /** Hands the graph the notes as they now are. */
        noteDraw() {
            if (window.setChartAnnotations) {
                // Plain copies: the chart has no business holding Alpine's proxies.
                window.setChartAnnotations(this.notes.map((n) => ({ ...n })))
            }
        },

        get hasNotes() { return this.notes.length > 0 },
        get hasNoNotes() { return this.notes.length === 0 },
        get noteFormClass() { return this.noteFormOpen ? '' : 'hidden' },
        get noteAddClass() { return this.noteFormOpen ? 'hidden' : '' },
        get hasNoteError() { return !!this.noteError },
        get noteSubmitLabel() {
            if (this.noteBusy) return 'Saving...'
            return this.noteEditing ? 'Save note' : 'Add note'
        },
        get noteSaveClass() {
            return this.noteBusy
                ? 'bg-gray-400 cursor-not-allowed'
                : 'bg-blue-600 hover:bg-blue-700'
        },

        noteFocus() {
            const focus = () => {
                const field = this.$refs.noteText
                if (!field) return false
                field.focus()
                return document.activeElement === field
            }
            queueMicrotask(() => { if (!focus()) this.$nextTick(focus) })
        },

        openNoteForm() {
            this.noteFormOpen = true
            this.noteFocus()
        },

        openNoteEdit(note) {
            this.noteEditing = note
            this.noteDay = note.day
            this.noteText = note.note
            this.noteError = null
            this.noteDeletingId = null
            this.noteFormOpen = true
            this.noteFocus()
        },

        closeNoteForm() {
            this.noteFormOpen = false
            this.noteEditing = null
            this.noteDay = this.noteLastDay
            this.noteText = ''
            this.noteError = null
        },

        askNoteDelete(note) { this.noteDeletingId = note.id },
        cancelNoteDelete() { this.noteDeletingId = null },

        /** Whether a day is one the graph is showing. YYYY-MM-DD sorts as text. */
        noteIsShown(day) {
            return (!this.noteFirstDay || day >= this.noteFirstDay)
                && (!this.noteLastDay || day <= this.noteLastDay)
        },

        noteToast(message, type) {
            window.dispatchEvent(new CustomEvent('toast', {
                detail: type ? { message, type } : { message },
            }))
        },

        /** The server's reason for refusing, in a form a person can read. */
        noteReason(data, fallback) {
            const first = data && Array.isArray(data.details) ? data.details[0] : null
            if (first && first.msg) return String(first.msg).replace(/^Value error, /, '')
            if (data && typeof data.detail === 'string') return data.detail
            if (data && typeof data.message === 'string') return data.message
            return fallback
        },

        async saveNote() {
            if (this.noteBusy) return
            this.noteBusy = true
            this.noteError = null
            const editing = this.noteEditing
            const base = '/api/v1/annotations'
            const query = `?website_id=${encodeURIComponent(this.noteSiteId)}`

            try {
                const response = await fetch(
                    editing ? `${base}/${editing.id}${query}` : `${base}${query}`,
                    {
                        method: editing ? 'PUT' : 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ day: this.noteDay, note: this.noteText }),
                    }
                )
                const data = await response.json().catch(() => ({}))
                if (!response.ok) {
                    this.noteError = this.noteReason(data, 'Could not save the note.')
                    return
                }

                const saved = { id: data.id, day: data.day, note: data.note }
                const others = this.notes.filter((n) => n.id !== saved.id)
                const shown = this.noteIsShown(saved.day)
                if (shown) others.push(saved)
                others.sort((a, b) => (a.day < b.day ? -1 : a.day > b.day ? 1 : a.id - b.id))
                this.notes = others
                this.noteDraw()
                this.closeNoteForm()
                this.noteToast(shown
                    ? 'Note saved'
                    : 'Note saved. Its day is outside the period shown.')
            } catch (error) {
                console.error('Error saving note:', error)
                this.noteError = 'Could not save the note. Please try again.'
            } finally {
                this.noteBusy = false
            }
        },

        async deleteNote(note) {
            if (this.noteBusy) return
            this.noteBusy = true
            try {
                const response = await fetch(
                    `/api/v1/annotations/${note.id}?website_id=${encodeURIComponent(this.noteSiteId)}`,
                    { method: 'DELETE', credentials: 'same-origin' }
                )
                if (!response.ok) {
                    const data = await response.json().catch(() => ({}))
                    this.noteToast(this.noteReason(data, 'Could not delete the note.'), 'error')
                    return
                }
                this.notes = this.notes.filter((n) => n.id !== note.id)
                this.noteDeletingId = null
                if (this.noteEditing && this.noteEditing.id === note.id) this.closeNoteForm()
                this.noteDraw()
                this.noteToast('Note deleted')
            } catch (error) {
                console.error('Error deleting note:', error)
                this.noteToast('Could not delete the note. Please try again.', 'error')
            } finally {
                this.noteBusy = false
            }
        },
    }))

    /**
     * One note in the list. The loop variable `note` is in scope, and the
     * getters hand the template plain names, prefixed so that none of them
     * shadows a field of chartNotes.
     */
    Alpine.data('chartNoteRow', () => ({
        // 'Nov 12, 2026', read from the text. Through Date it would be the
        // day before for anyone west of UTC.
        get rowDay() {
            const day = String(this.note.day)
            const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
            return `${months[Number(day.slice(5, 7)) - 1]} ${Number(day.slice(8, 10))}, ${day.slice(0, 4)}`
        },
        get rowNote() { return this.note.note },
        get rowIsDeleting() { return this.noteDeletingId === this.note.id },
        get rowIsNotDeleting() { return this.noteDeletingId !== this.note.id },
        rowEdit() { this.openNoteEdit(this.note) },
        rowAskDelete() { this.askNoteDelete(this.note) },
        rowDelete() { this.deleteNote(this.note) },
    }))

    /** One property filter chip. */
    Alpine.data('propertyChip', () => ({
        get key() { return this.chip.key },
        get value() { return this.chip.value },
        remove() { this.removePropertyFilter(this.chip.key) },
    }))

    /**
     * The filter dialog: a dimension, a condition and a value.
     *
     * "Custom property" is one of the dimensions. It takes a key as well,
     * and only the condition "is": the server matches properties by
     * containment, which has no "contains part of the value".
     *
     * The names are long because this sits inside websitePage and Alpine
     * merges the two scopes: a plain `value` or `open` here would shadow
     * whatever the page component calls the same thing.
     */
    Alpine.data('filterDialog', () => ({
        filterOpen: false,
        filterDimension: 'page',
        filterOperator: 'is',
        filterKey: '',
        filterValue: '',

        get dimensionChoice() { return modelFor(this, 'filterDimension') },
        get operatorChoice() { return modelFor(this, 'filterOperator') },
        get propertyKey() { return modelFor(this, 'filterKey') },
        get valueField() { return modelFor(this, 'filterValue') },
        get isOpen() { return this.filterOpen },
        get isProperty() { return this.filterDimension === 'property' },
        // A goal is picked from a list of the site's goals, not typed.
        get isGoal() { return this.filterDimension === 'goal' },
        get isTyped() { return this.filterDimension !== 'goal' },

        toggle() { this.filterOpen = !this.filterOpen },
        close() { this.filterOpen = false },

        /** On an <option>: whether the chosen dimension takes this condition. */
        get operatorDisabled() {
            return !this.operatorsFor(this.filterDimension).includes(this.$el.value)
        },

        /** A condition the new dimension does not take falls back to "is". */
        dimensionChanged() {
            if (!this.operatorsFor(this.filterDimension).includes(this.filterOperator)) {
                this.filterOperator = 'is'
            }
            // The list shows its first goal as chosen, so the value is that
            // goal until another is picked. Leaving the list, a goal's id is
            // no value for anything else.
            const choice = this.$root.querySelector('[data-goal-choice]')
            if (this.isGoal) this.filterValue = choice ? choice.value : ''
            else if (choice && this.filterValue === choice.value) this.filterValue = ''
        },

        addFilter() {
            const value = this.filterValue.trim()
            if (!value) return
            // applyTypedFilter and applyPropertyFilter live on the page
            // component, which is up the scope chain.
            if (this.isProperty) {
                const key = this.filterKey.trim()
                if (!key) return
                this.applyPropertyFilter(key, value)
            } else {
                if (!this.operatorsFor(this.filterDimension).includes(this.filterOperator)) return
                this.applyTypedFilter(this.filterDimension, this.filterOperator, value)
            }
            this.filterOpen = false
        },
    }))

    /** The anomaly panel. */
    Alpine.data('anomalyPanel', () => ({
        anomalies: [],
        loading: true,
        error: null,
        dismissed: [],
        websiteId: '',

        init() {
            this.websiteId = this.$el.dataset.websiteId
            this.fetchAnomalies()
        },

        get isLoading() { return this.loading },
        get hasError() { return !this.loading && !!this.error },
        get hasAnomalies() {
            return !this.loading && !this.error && this.anomalies.length > 0
        },
        get isEmpty() {
            return !this.loading && !this.error && this.anomalies.length === 0
        },
        get spinnerClass() { return this.loading ? 'animate-spin' : '' },

        get visibleAnomalies() {
            return this.anomalies
                .map((anomaly, index) => ({ anomaly, index }))
                .filter((entry) => !this.dismissed.includes(entry.index))
        },

        async fetchAnomalies() {
            try {
                this.loading = true
                const response = await fetch(`/api/v1/anomalies/${this.websiteId}`)
                const data = await response.json()
                if (response.ok) {
                    this.anomalies = data.anomalies || []
                } else {
                    this.error = data.detail || 'Failed to fetch anomalies'
                }
            } catch (err) {
                this.error = 'Network error'
            } finally {
                this.loading = false
            }
        },
    }))

    /** One anomaly card. */
    Alpine.data('anomalyCard', () => ({
        get anomaly() { return this.entry.anomaly },
        get severity() { return this.anomaly.severity },
        get message() { return this.anomaly.message },
        get severityClasses() {
            if (this.severity === 'high') return 'border-red-200 bg-red-50'
            if (this.severity === 'medium') return 'border-yellow-200 bg-yellow-50'
            return 'border-blue-200 bg-blue-50'
        },
        get severityBadgeClasses() {
            if (this.severity === 'high') return 'bg-red-100 text-red-800'
            if (this.severity === 'medium') return 'bg-yellow-100 text-yellow-800'
            return 'bg-blue-100 text-blue-800'
        },
        get severityIcon() {
            if (this.severity === 'high') return '/static/img/icons.svg#i-warn'
            if (this.severity === 'medium') return '/static/img/icons.svg#i-bolt'
            return '/static/img/icons.svg#i-info'
        },
        get typeLabel() {
            return {
                traffic_spike: 'Traffic Spike',
                bot_attack: 'Bot Attack',
                geographic_anomaly: 'Geographic Anomaly',
                referrer_spam: 'Referrer Spam',
                idle_surge: 'Automated Traffic',
            }[this.anomaly.type] || this.anomaly.type
        },
        get hasPageviews() { return !!this.anomaly.current_pageviews },
        get pageviews() { return this.anomaly.current_pageviews },
        get hasBaseline() { return !!this.anomaly.baseline_avg },
        get baseline() { return this.anomaly.baseline_avg.toFixed(1) },
        get hasSpikeRatio() { return !!this.anomaly.spike_ratio },
        get spikeRatio() { return `${this.anomaly.spike_ratio.toFixed(2)}x` },
        get hasVisitorCount() { return !!this.anomaly.visitor_count },
        get visitorCount() { return this.anomaly.visitor_count },
        get hasCountry() { return !!this.anomaly.country },
        get country() { return this.anomaly.country },
        get hasTimestamp() { return !!this.anomaly.timestamp },
        get timestamp() {
            const date = new Date(this.anomaly.timestamp)
            return date.toLocaleString()
        },
        dismiss() { this.dismissed.push(this.entry.index) },
    }))

    /** The top-pages list, with its share-of-total worked out here. */
    Alpine.data('topPagesList', () => ({
        topPages: [],
        totalPageviews: 0,

        init() {
            const el = document.getElementById('top-pages-data')
            this.topPages = el ? JSON.parse(el.textContent) : []
            this.totalPageviews = Number(this.$el.dataset.totalPageviews || 0)
        },

        get pageRows() {
            // Bars against the top row, as applyShareBars in dashboard.js does.
            const top = Math.max(0, ...this.topPages.map((p) => p.views))
            return this.topPages.map((page) => ({
                path: page.path,
                views: page.views,
                // null when no visitor on that page reported a depth, which
                // is not the same as 0%, so the row then says nothing.
                scroll: page.avg_scroll === null || page.avg_scroll === undefined
                    ? ''
                    : `${page.avg_scroll}% read`,
                pct: top ? (page.views / top) * 100 : 0,
                share: shareOf(page.views, this.totalPageviews),
            }))
        },
    }))

    /** The referrers list. */
    Alpine.data('topReferrersList', () => ({
        topReferrers: [],
        totalPageviews: 0,

        init() {
            const el = document.getElementById('top-referrers-data')
            this.topReferrers = el ? JSON.parse(el.textContent) : []
            this.totalPageviews = Number(this.$el.dataset.totalPageviews || 0)
        },

        get referrerRows() {
            const top = Math.max(0, ...this.topReferrers.map((r) => r.views))
            return this.topReferrers.map((entry) => entry.source !== undefined
                // A source (#169): clicking it shows its own addresses.
                ? {
                    source: entry.source,
                    referrer: entry.source,
                    name: SOURCE_NAMES[entry.source] || entry.source,
                    views: entry.views,
                    icon: sourceIcon(entry.source),
                    pct: top ? (entry.views / top) * 100 : 0,
                    share: shareOf(entry.views, this.totalPageviews),
                }
                : {
                    // The stored value: what the filter is set to, and the tooltip.
                    referrer: entry.referrer,
                    name: referrerName(entry.referrer),
                    views: entry.views,
                    icon: referrerIcon(entry.referrer),
                    pct: top ? (entry.views / top) * 100 : 0,
                    share: shareOf(entry.views, this.totalPageviews),
                })
        },
    }))

    /** What a row in either of those two lists shows. */
    const rowFields = () => ({
        get hasScroll() { return !!this.row.scroll },
        get path() { return this.row.path },
        get referrer() { return this.row.referrer },
        get name() { return this.row.name },
        get icon() { return this.row.icon },
        get views() { return this.row.views.toLocaleString('en-US') },
        get scroll() { return this.row.scroll },
        get share() { return this.row.share },
        /** The share bar behind the row (.rank-row in theme.css). */
        get barStyle() { return { '--share': `${Math.min(100, this.row.pct || 0)}%` } },
    })

    /** A row on the owner's page: clicking it filters the dashboard by it. */
    Alpine.data('listRow', () => composed(rowFields(), {
        applyFilter() {
            const filters = this.filters
            if (this.row.path !== undefined) filters.page = this.row.path
            else if (this.row.source !== undefined) filters.source = this.row.source
            else filters.referrer = this.row.referrer
            this.updateDashboard()
        },
        get activeClass() {
            const active = this.row.path !== undefined
                ? this.filters.page === this.row.path
                : this.row.source !== undefined
                    ? this.filters.source === this.row.source
                    : this.filters.referrer === this.row.referrer
            return active ? 'is-active' : ''
        },
    }))

    /** The same row on the shared dashboard, where nothing filters. */
    Alpine.data('plainRow', rowFields)
})
