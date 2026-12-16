const { Plugin, PluginSettingTab, Setting, Modal, Notice, FileSystemAdapter } = require("obsidian");
const { execFile } = require("child_process");
const { randomUUID, createHash } = require("crypto");

const WORKSPACE = "cairntir-sync/workspace.json";
const OUTBOX = "cairntir-sync/outbox";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const DEFAULTS = { pythonExecutable: "", cairntirHome: "", wing: "" };

function explain(error) {
    return typeof error === "string" ? error.slice(0, 300) : "See the sync report for details.";
}

function committedReceipt(result, request) {
    const receipt = result && result.receipt;
    if (!receipt || result.status !== "committed" ||
        receipt.schema !== "cairntir.obsidian-correction-receipt.v1" ||
        receipt.status !== "committed" || !UUID.test(receipt.request_id) ||
        result.file !== OUTBOX + "/" + receipt.request_id + ".json" ||
        !Number.isSafeInteger(receipt.source_drawer_id) || receipt.source_drawer_id <= 0 ||
        !UUID.test(receipt.source_identity) ||
        !Number.isSafeInteger(receipt.correction_drawer_id) || receipt.correction_drawer_id <= 0 ||
        typeof receipt.content_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(receipt.content_sha256) ||
        typeof receipt.replayed !== "boolean") return false;
    return !request || (
        receipt.request_id === request.request_id &&
        receipt.source_drawer_id === request.source_drawer_id &&
        receipt.source_identity === request.source_identity &&
        receipt.content_sha256 === createHash("sha256").update(request.content, "utf8").digest("hex")
    );
}

function questionReceipt(result, request) {
    const receipt = result && result.receipt;
    if (!receipt || result.status !== "committed" ||
        receipt.schema !== "cairntir.question-receipt.v1" || receipt.status !== "committed" ||
        !UUID.test(receipt.request_id) || !UUID.test(receipt.question_id) ||
        result.file !== OUTBOX + "/" + receipt.request_id + ".json" ||
        !Number.isSafeInteger(receipt.question_drawer_id) || receipt.question_drawer_id <= 0 ||
        typeof receipt.question_sha256 !== "string" || !/^[0-9a-f]{64}$/.test(receipt.question_sha256) ||
        typeof receipt.replayed !== "boolean" || !["open", "resolve"].includes(receipt.operation)) return false;
    if (receipt.operation === "open" ? receipt.resolution_drawer_id !== null :
        !Number.isSafeInteger(receipt.resolution_drawer_id) || receipt.resolution_drawer_id <= 0) return false;
    if (!request) return true;
    return receipt.request_id === request.request_id &&
        request.schema === "cairntir.question-" + receipt.operation + ".v1" &&
        (receipt.operation === "open" ?
            receipt.question_sha256 === createHash("sha256").update(request.content, "utf8").digest("hex") :
            receipt.question_id === request.question_id &&
            receipt.question_drawer_id === request.question_drawer_id &&
            receipt.question_sha256 === request.question_sha256);
}

function evidenceReference(workspace, id, wing) {
    const matches = workspace.drawers.filter(entry => entry && entry.drawer_id === id);
    const entry = matches.length === 1 ? matches[0] : null;
    if (!entry || entry.wing !== wing || !Number.isSafeInteger(id) || id <= 0 ||
        typeof entry.source_identity !== "string" || !UUID.test(entry.source_identity) ||
        typeof entry.content !== "string" || typeof entry.content_sha256 !== "string" ||
        createHash("sha256").update(entry.content, "utf8").digest("hex") !== entry.content_sha256) {
        throw new Error("Evidence is unavailable or changed. Refresh the workspace and reopen the form.");
    }
    return { drawer_id: id, source_identity: entry.source_identity, content_sha256: entry.content_sha256 };
}

class QuestionModal extends Modal {
    constructor(plugin, operation, config, workspace, questions, selected) {
        super(plugin.app);
        Object.assign(this, { plugin, operation, config, workspace, questions, selected });
        this.content = "";
        this.room = "questions";
        this.owner = "";
        this.evidence = "";
        this.controls = [];
        this.pending = null;
        this.submitting = false;
    }

    onOpen() {
        const opening = this.operation === "open";
        this.titleEl.setText(opening ? "Open question" : "Resolve question");
        if (!opening) {
            new Setting(this.contentEl).setName("Question").addDropdown(field => {
                for (const entry of this.questions) field.addOption(entry.question_id, entry.content.slice(0, 100));
                field.setValue(this.selected.question_id).onChange(value => {
                    this.selected = this.questions.find(entry => entry.question_id === value);
                });
                this.controls.push(field);
            });
        }
        new Setting(this.contentEl).setName(opening ? "Question text" : "Resolution")
            .addTextArea(field => {
                field.setValue(this.content).onChange(value => { this.content = value; });
                field.inputEl.rows = 12;
                this.controls.push(field);
            });
        if (opening) {
            for (const [key, label] of [["room", "Room"], ["owner", "Owner (optional)"]]) {
                new Setting(this.contentEl).setName(label).addText(field => {
                    field.setValue(this[key]).onChange(value => { this[key] = value; });
                    this.controls.push(field);
                });
            }
        }
        new Setting(this.contentEl).setName("Evidence memory IDs")
            .setDesc(opening ? "Optional, separated by commas." : "At least one supporting memory; separate IDs by commas.")
            .addText(field => {
                field.setValue(this.evidence).onChange(value => { this.evidence = value; });
                this.controls.push(field);
            });
        new Setting(this.contentEl)
            .addButton(button => button.setButtonText("Cancel").onClick(() => this.close()))
            .addButton(button => {
                this.submitButton = button;
                button.setButtonText(opening ? "Record question" : "Submit resolution")
                    .setCta().onClick(() => this.submit());
            });
    }

    async submit() {
        if (this.submitting) return;
        this.submitting = true;
        this.submitButton.setDisabled(true);
        try {
            if (JSON.stringify(this.config) !== JSON.stringify(this.plugin.configuration())) {
                throw new Error("Settings changed. Restore them to retry, or reopen the form.");
            }
            if (!this.pending) {
                if (!this.content.trim()) throw new Error("Enter the question or resolution text.");
                const tokens = this.evidence.trim() ? this.evidence.split(",").map(value => value.trim()) : [];
                if (tokens.some(value => !/^[1-9][0-9]*$/.test(value))) throw new Error("Use positive memory IDs separated by commas.");
                const ids = tokens.map(Number);
                if (new Set(ids).size !== ids.length) throw new Error("Select each evidence memory only once.");
                if (this.operation === "resolve" && !ids.length) throw new Error("Select supporting evidence for the resolution.");
                const fresh = await this.plugin.readQuestionWorkspace(this.config);
                const evidence = ids.map(id => {
                    const before = evidenceReference(this.workspace, id, this.config.wing);
                    const after = evidenceReference(fresh, id, this.config.wing);
                    if (JSON.stringify(before) !== JSON.stringify(after)) throw new Error("Selected evidence changed. Refresh and reopen the form.");
                    return before;
                });
                const request = {
                    schema: "cairntir.question-" + this.operation + ".v1",
                    request_id: randomUUID(), wing: this.config.wing, content: this.content, evidence
                };
                if (this.operation === "open") {
                    if (!/^[a-z0-9][a-z0-9._:-]{0,62}[a-z0-9]$/.test(this.room)) throw new Error("Enter a valid Cairntir room identifier.");
                    request.room = this.room;
                    request.owner = this.owner.trim() ? this.owner : null;
                } else {
                    const register = await this.plugin.readQuestionRegister(this.config);
                    const current = register.questions.find(entry => entry.question_id === this.selected.question_id);
                    if (!current || current.status !== "open" || current.drawer_id !== this.selected.drawer_id ||
                        current.content_sha256 !== this.selected.content_sha256) throw new Error("The question changed. Refresh and reopen the resolution.");
                    Object.assign(request, {
                        question_id: current.question_id, question_drawer_id: current.drawer_id,
                        question_sha256: current.content_sha256
                    });
                }
                const file = OUTBOX + "/" + request.request_id + ".json";
                try {
                    if (!await this.app.vault.adapter.exists(OUTBOX)) await this.app.vault.createFolder(OUTBOX);
                    await this.app.vault.create(file, JSON.stringify(request, null, 2) + "\n");
                } catch {
                    throw new Error("Could not queue the request. Check vault permissions and retry.");
                }
                this.pending = { file, request };
                for (const field of this.controls) field.setDisabled(true);
                this.submitButton.setButtonText("Retry request");
            }
            const report = await this.plugin.sync(this.config);
            const matches = report.results.filter(result => result.file === this.pending.file);
            const result = matches.length === 1 ? matches[0] : null;
            if (!questionReceipt(result, this.pending.request)) {
                throw new Error("No matching acknowledgement. Request retained; review the sync report and retry.");
            }
            if (result.receipt_written === false) {
                new Notice("Question saved in Cairntir; acknowledgement writing failed. Request retained; retry.");
            } else if (report.projection.status === "error") {
                new Notice("Question saved in Cairntir; workspace refresh failed. Request retained; retry.");
            } else {
                new Notice(this.operation === "open" ? "Question saved in Cairntir." : "Question resolution saved in Cairntir.");
                this.close();
            }
        } catch (error) {
            new Notice(error.message);
        } finally {
            this.submitting = false;
            this.submitButton.setDisabled(false);
        }
    }

    onClose() {
        this.contentEl.empty();
        if (this.plugin.activeModal === this) this.plugin.activeModal = null;
    }
}

class CorrectionModal extends Modal {
    constructor(plugin, entry, config) {
        super(plugin.app);
        this.plugin = plugin;
        this.entry = entry;
        this.config = config;
        this.content = entry.content;
        this.pending = null;
        this.submitting = false;
    }

    onOpen() {
        this.titleEl.setText("Correct current memory");
        new Setting(this.contentEl)
            .setName("Correction")
            .setDesc("Submit a new memory that supersedes this version. History is preserved.")
            .addTextArea((text) => {
                this.text = text;
                text.setValue(this.content).onChange((value) => { this.content = value; });
                text.inputEl.rows = 16;
            });
        new Setting(this.contentEl)
            .addButton((button) => button.setButtonText("Cancel").onClick(() => this.close()))
            .addButton((button) => {
                this.submitButton = button;
                button.setButtonText("Submit correction").setCta().onClick(() => this.submit());
            });
    }

    async submit() {
        if (this.submitting) return;
        this.submitting = true;
        this.submitButton.setDisabled(true);
        try {
            if (JSON.stringify(this.config) !== JSON.stringify(this.plugin.configuration())) {
                throw new Error("Settings changed. Restore them to retry this request, or reopen the correction.");
            }
            if (!this.pending) {
                const current = await this.plugin.readEntry(this.entry.note, this.config);
                if (current.drawer_id !== this.entry.drawer_id ||
                    current.source_identity !== this.entry.source_identity ||
                    current.content_sha256 !== this.entry.content_sha256) {
                    throw new Error("The memory changed. Refresh the workspace and reopen the correction.");
                }
                this.pending = await this.plugin.queueCorrection(this.entry, this.content, this.config);
                this.text.setDisabled(true);
                this.submitButton.setButtonText("Retry request");
            }
            const report = await this.plugin.sync(this.config);
            const matches = report.results.filter((result) => result.file === this.pending.file);
            const result = matches.length === 1 ? matches[0] : null;
            if (!committedReceipt(result, this.pending.request)) {
                const detail = result && result.status === "rejected"
                    ? "Correction rejected: " + explain(result.error)
                    : "The correction has no matching commit receipt.";
                throw new Error(detail + " Request retained. Retry refresh, or reopen the current memory after resolving the error.");
            }
            if (result.receipt_written === false) {
                new Notice("Correction saved in Cairntir; its receipt could not be written. Request retained. Retry this request.");
            } else if (report.projection.status === "error") {
                new Notice("Correction saved in Cairntir; workspace refresh failed. Request retained. Retry refresh.");
            } else {
                new Notice("Correction saved in Cairntir.");
                this.close();
            }
        } catch (error) {
            new Notice(error.message);
        } finally {
            this.submitting = false;
            this.submitButton.setDisabled(false);
        }
    }

    onClose() {
        this.contentEl.empty();
        if (this.plugin.activeModal === this) this.plugin.activeModal = null;
    }
}

// Study files stay local unless the owner connects a dedicated notebook for this project.
function installCuration(plugin) {
    const key = "lessons", category = "projects";
    const hash = /^[a-f0-9]{64}$/;
    const categories = ["projects", "patterns", "rules", "walkthroughs"];
    const busy = () => plugin.activeModal || plugin.syncing || plugin.unloaded;

    function ensure(ok) {
        if (!ok) throw new Error("Study selection changed or unavailable.");
    }

    function folders(config) {
        const path = require("path");
        ensure(!plugin.unloaded && JSON.stringify(plugin.configuration()) === JSON.stringify(config));
        ensure(path.isAbsolute(config.cairntirHome) && path.isAbsolute(config.pythonExecutable));
        ensure(/^[a-z0-9][a-z0-9._-]{0,62}[a-z0-9]$/.test(config.wing) &&
            !/^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\.|$)/i.test(config.wing));
        const root = path.join(config.cairntirHome, "notebooks", config.wing);
        return { study: path.join(root, "study"), uploads: path.join(root, "uploads") };
    }

    function read(file, limit = 1024 * 1024) {
        const fs = require("fs"), path = require("path");
        const stat = fs.lstatSync(file);
        ensure(stat.isFile() && stat.size <= limit && !path.relative(file, fs.realpathSync(file)));
        return fs.readFileSync(file);
    }

    function snapshot(config) {
        const fs = require("fs"), path = require("path");
        const { study, uploads } = folders(config);
        const pointer = path.join(study, "CURRENT.json");
        if (!fs.existsSync(pointer)) {
            ensure(!fs.existsSync(study) || !fs.readdirSync(study).length);
            return { study, uploads, generation: null, sources: [] };
        }
        const { schema, generation } = JSON.parse(read(pointer, 1024));
        ensure(schema === "cairntir.study-current.v1" && typeof generation === "string" && hash.test(generation));
        const raw = read(path.join(study, "generations", generation, "manifest.json"));
        ensure(createHash("sha256").update(raw).digest("hex") === generation);
        const manifest = JSON.parse(raw);
        ensure(manifest.schema === "cairntir.study-sources.v1" &&
            manifest.wing === config.wing && manifest.notebook_key === key &&
            Array.isArray(manifest.sources) && manifest.sources.length === categories.length);
        for (const name of categories) {
            const source = manifest.sources.find(s => s.category === name);
            ensure(source && hash.test(source.revision) && Array.isArray(source.selected) && Array.isArray(source.cited));
        }
        return { study, uploads, generation, sources: manifest.sources };
    }

    function checkFiles(state) {
        const fs = require("fs"), path = require("path");
        ensure(state.generation && !path.relative(state.uploads, fs.realpathSync(state.uploads)));
        for (const row of state.sources) {
            const name = row.category + "-" + row.revision.slice(0, 12) + ".md";
            const raw = read(path.join(state.uploads, name), 8 * 1024 * 1024);
            ensure(createHash("sha256").update(raw).digest("hex") === row.revision);
        }
        ensure(fs.readdirSync(state.uploads).length === categories.length + 1);
        read(path.join(state.uploads, "DELIVERED.json"));
    }

    function execute(config, args, timeout) {
        folders(config);
        const env = { ...process.env, CAIRNTIR_HOME: config.cairntirHome,
            CAIRNTIR_DISABLE_AUTOREGISTER: "1", CAIRNTIR_DISABLE_UPDATE_CHECK: "1",
            PYTHONUTF8: "1" };
        for (const key of Object.keys(env)) {
            if (key.toUpperCase() === "CAIRNTIR_NOTEBOOKLM_TOKEN") delete env[key];
        }
        return new Promise((resolve, reject) => {
            plugin.syncProcess = execFile(config.pythonExecutable, args,
                { env, windowsHide: true, timeout, maxBuffer: 4 * 1024 * 1024, shell: false },
                (error, stdout) => {
                    plugin.syncProcess = null;
                    try {
                        ensure(!error);
                        resolve(JSON.parse(stdout));
                    } catch {
                        reject(new Error("Unconfirmed local study operation."));
                    }
                });
        });
    }

    async function cli(config, args) {
        const receipt = await execute(config,
            ["-I", "-B", "-X", "utf8", "-m", "cairntir", ...args], 120000);
        ensure(receipt.notebooklm?.status === "UNVERIFIED");
        return receipt;
    }

    async function active(config, action) {
        const note = plugin.app.workspace.getActiveFile()?.path;
        const entry = await plugin.readEntry(note, config, action);
        ensure(plugin.configuration().wing === config.wing && entry.wing === config.wing &&
            (action === "remove" || entry.current === true) &&
            note === plugin.app.workspace.getActiveFile()?.path && note === entry.note &&
            note === "cairntir-sync/memory/drawer-" + entry.drawer_id + ".md");
        return entry;
    }

    // Only explicit selections must be current. A citation may preserve corrected history.
    async function obsolete(config, state) {
        const manifest = await plugin.readQuestionWorkspace(config);
        ensure(state.generation === snapshot(config).generation);
        const byIdentity = new Map();
        for (const row of manifest.drawers) {
            ensure(!byIdentity.has(row.source_identity));
            byIdentity.set(row.source_identity, row);
        }
        const stale = [];
        for (const source of state.sources) {
            for (const identity of source.selected) {
                const row = byIdentity.get(identity);
                ensure(typeof identity === "string" && UUID.test(identity) && row?.wing === config.wing &&
                    Number.isSafeInteger(row.drawer_id) && row.drawer_id > 0 && typeof row.current === "boolean" &&
                    row.note === "cairntir-sync/memory/drawer-" + row.drawer_id + ".md" &&
                    typeof row.content === "string" &&
                    createHash("sha256").update(row.content, "utf8").digest("hex") === row.content_sha256);
                if (!row.current) stale.push({ category: source.category, id: row.drawer_id, identity });
            }
        }
        return stale;
    }

    function staleNotice(stale) {
        const item = stale.find(row => row.category !== category) || stale[0];
        new Notice("Study selection #" + item.id + " is superseded. " + (item.category === category ?
            "Open that memory and run Remove selected memory from local NotebookLM study." :
            "Remove it from " + item.category + " with Cairntir study-curate."));
    }

    function notebookURL(value) {
        const match = /^https:\/\/(notebook(?:lm)?\.google\.com)\/notebook\/([a-fA-F0-9-]+)\/?(?:\?addSource=true)?$/.exec(value.trim());
        if (!match || !UUID.test(match[2].toLowerCase())) return null;
        const id = match[2].toLowerCase();
        return { id, url: "https://" + match[1] + "/notebook/" + id };
    }

    function fly(config, action, args = []) {
        const path = require("path");
        const { configDir, adapter } = plugin.app.vault;
        ensure(configDir && !path.isAbsolute(configDir) && !configDir.split(/[\\/]/).includes("..") &&
            plugin.manifest.id === "cairntir-workspace");
        const helper = path.join(adapter.getBasePath(), configDir, "plugins", plugin.manifest.id, "fly_sync", "sync.py");
        return execute(config,
            ["-I", "-B", "-X", "utf8", helper, action, "--wing", config.wing, ...args],
            action === "status" ? 15000 : 720000);
    }

    async function destination(config) {
        const result = await fly(config, "status");
        if (result.status === "disconnected") return null;
        ensure(result.status === "connected" && typeof result.notebook_id === "string" && UUID.test(result.notebook_id));
        return result.notebook_id;
    }

    const retry = "NotebookLM sync unconfirmed. Check CAIRNTIR_FLYPOSTER_HOME, Flyposter sign-in and owner-only access, then use Sync personal NotebookLM now.";
    const warning = "Flyposter sends four Markdown files, including cited history, to the signed-in Google account. " +
        "Updated revisions replace earlier sources managed by Cairntir.";
    async function deliver(config, state, id, connection) {
        const modal = plugin.activeModal;
        const expected = connection ? null : id;
        ensure(await destination(config) === expected);
        const stale = await obsolete(config, state);
        if (stale.length) return staleNotice(stale);
        checkFiles(state);
        ensure(plugin.activeModal === modal && (!connection || modal === connection.modal));
        const args = ["--generation", state.generation];
        if (connection) args.push("--notebook", connection.url);
        else args.push("--expected-notebook", id);
        new Notice("Syncing four study files through Flyposter • " + config.wing);
        const receipt = await fly(config, connection ? "connect" : "sync", args);
        ensure(receipt.status === "matched" && receipt.notebook_id === id &&
            receipt.generation === state.generation && snapshot(config).generation === state.generation);
        new Notice("NotebookLM matched all four study files • " + config.wing);
    }

    class NotebookReview extends Modal {
        constructor(config, state) {
            super(plugin.app);
            this.config = config;
            this.state = state;
            this.url = "";
        }

        onOpen() {
            const count = field => new Set(this.state.sources.flatMap(row => row[field])).size;
            this.titleEl.setText("Connect personal NotebookLM • " + this.config.wing);
            new Setting(this.contentEl).setName("Dedicated private notebook")
                .setDesc("Paste the URL of an empty private notebook for this project. Check the active Google account in Flyposter first.")
                .addText(field => {
                    this.input = field;
                    field.setValue(this.url).onChange(value => { this.url = value; });
                });
            new Setting(this.contentEl).setName("Flyposter + Agents on Windows")
                .setDesc("Set CAIRNTIR_FLYPOSTER_HOME to your trusted Flyposter folder and restart Obsidian after changing it.");
            new Setting(this.contentEl).setName("Sync now and after every approved study change")
                .setDesc(warning + " This includes Projects, Patterns, Rules and Walkthroughs.");
            new Setting(this.contentEl).setName("Selected memories · " + count("selected") + "   Cited memories · " + count("cited"))
                .setDesc("Use Disconnect personal NotebookLM to stop automatic sync. Existing Google copies remain in the notebook.");
            new Setting(this.contentEl)
                .addButton(button => button.setButtonText("Cancel").onClick(() => this.close()))
                .addButton(button => {
                    this.confirm = button;
                    button.setButtonText("Connect and sync four files").setCta().onClick(() => this.submit());
                });
        }

        async submit() {
            if (plugin.activeModal !== this || plugin.syncing || plugin.unloaded) return;
            const target = notebookURL(this.url);
            if (!target) return new Notice("Paste the full notebook.google.com or notebooklm.google.com notebook URL without extra parameters.");
            plugin.syncing = true;
            this.confirm.setDisabled(true);
            this.input.setDisabled(true);
            try {
                await deliver(this.config, this.state, target.id, { url: target.url, modal: this });
            } catch {
                try {
                    const bound = await destination(this.config);
                    if (!bound) {
                        new Notice("No notebook connected. Check Flyposter sign-in and the private notebook URL, then connect again.");
                    } else if (bound === target.id) {
                        new Notice("Automatic sync is connected. " + retry + " Use Disconnect personal NotebookLM to stop it.", 12000);
                    } else {
                        new Notice("Another notebook is connected. Check the project before syncing.");
                    }
                } catch {
                    new Notice("Connection status unknown. Check the notebook and disconnect before selecting more memories.", 12000);
                }
            } finally {
                plugin.syncing = false;
                if (plugin.activeModal === this) this.close();
            }
        }

        onClose() {
            this.contentEl.empty();
            if (plugin.activeModal === this) plugin.activeModal = null;
        }
    }

    async function notebook(action) {
        if (busy()) return new Notice("Finish the current workspace action first.");
        plugin.syncing = true;
        try {
            const config = plugin.configuration();
            const id = await destination(config);
            if (action === "connect") {
                if (id) return new Notice("A notebook is already connected. Sync now or disconnect it before changing notebooks.");
                const state = snapshot(config);
                if (!state.sources.some(source => source.selected.length)) {
                    return new Notice("Add a memory to local study before connecting NotebookLM.");
                }
                const stale = await obsolete(config, state);
                if (stale.length) return staleNotice(stale);
                checkFiles(state);
                if (plugin.activeModal) return;
                plugin.activeModal = new NotebookReview(config, state);
                plugin.activeModal.open();
            } else if (!id) {
                new Notice("No notebook connected. Use Connect and sync personal NotebookLM via Flyposter first.");
            } else if (action === "disconnect") {
                const result = await fly(config, "disconnect", ["--expected-notebook", id]);
                ensure(result.status === "disconnected");
                new Notice("Automatic sync stopped • " + config.wing + ". Existing Google copies are unchanged.");
            } else {
                await deliver(config, snapshot(config), id);
            }
        } catch {
            new Notice(action === "sync" ? retry : action === "disconnect" ?
                "Could not confirm disconnect. Verify the connection before your next study change." :
                "Check the local study files and install the complete Workspace plugin including fly_sync, then reconnect.");
        } finally {
            plugin.syncing = false;
        }
    }

    class StudyReview extends Modal {
        constructor(config, entry, action, state, others, target) {
            super(plugin.app);
            Object.assign(this, { config, entry, action, state, others, target });
        }

        onOpen() {
            const add = this.action === "add";
            const count = this.state.sources.reduce((sum, source) => sum + source.selected.length, 0);
            const scope = this.target ? "study and sync" : "local study";
            this.titleEl.setText((add ? "Add to " : "Remove from ") + scope + " • " + this.config.wing);
            new Setting(this.contentEl).setName("Memory #" + this.entry.drawer_id + " · Projects")
                .setDesc((add ? "Include the recorded memory in" : "Remove this selection from") +
                    " the Lessons collection. Your Obsidian annotations stay in the vault. " +
                    "Current selection size across all categories is " + count + ".");
            if (this.others.length) {
                new Setting(this.contentEl).setName("Also remove superseded selections from Projects")
                    .setDesc(this.others.map(row => "#" + row.id).join(", ") +
                        ". These memories have corrections. They stay in Cairntir history.");
            }
            new Setting(this.contentEl).setName("Personal NotebookLM folder")
                .setDesc("This rebuilds four local Markdown files. Selected memories can include cited history. " +
                    "Removing a selection preserves earlier versions and any citations in other sources. " +
                    (this.target ? warning : "Nothing is uploaded or removed from Google."));
            if (this.target) {
                new Setting(this.contentEl).setName("Automatic sync to NotebookLM").setDesc("Connected notebook · " + this.target);
            } else if (this.target === undefined) {
                new Setting(this.contentEl).setName("Connection unavailable")
                    .setDesc("This edit stays local until a later sync. Use Sync personal NotebookLM now to retry.");
            }
            new Setting(this.contentEl).setName("Local study files").setDesc(this.state.uploads);
            new Setting(this.contentEl)
                .addButton(button => button.setButtonText("Cancel").onClick(() => this.close()))
                .addButton(button => {
                    this.confirm = button;
                    const remove = this.others.length ? "Remove " + (1 + this.others.length) : "Remove";
                    button.setButtonText((add ? "Add" : remove) + (this.target ? " and sync" : " locally"))
                        .setCta().onClick(() => this.submit());
                });
        }

        async publish() {
            const { config, entry, action, state } = this;
            const args = ["study-curate", action, String(entry.drawer_id), "--category", category,
                "--wing", config.wing, "--notebook-key", key, "--output", state.study,
                "--source-identity", entry.source_identity, "--source-sha256", entry.content_sha256];
            if (state.generation) args.push("--expected-generation", state.generation);
            if (action === "remove") {
                for (const other of this.others) args.push("--also-remove", other.identity);
            }
            const receipt = await cli(config, args);
            const saved = snapshot(config);
            ensure(receipt.schema === "cairntir.study-export-receipt.v1" &&
                ["PUBLISHED", "UNCHANGED"].includes(receipt.status) &&
                saved.generation && saved.generation === receipt.generation);
            const selected = saved.sources.find(row => row.category === category).selected;
            ensure(selected.includes(entry.source_identity) === (action === "add") &&
                this.others.every(row => !selected.includes(row.identity)));
            return saved;
        }

        async submit() {
            if (plugin.activeModal !== this || plugin.syncing || plugin.unloaded) return;
            plugin.syncing = true;
            this.confirm.setDisabled(true);
            const { config, entry, state } = this;
            let staging = false;
            try {
                if (!this.saved) {
                    const stale = await obsolete(config, state);
                    const others = stale.filter(row => row.identity !== entry.source_identity);
                    ensure(JSON.stringify(others) === JSON.stringify(this.others));
                }
                const current = await active(config, this.action);
                ensure(plugin.activeModal === this && current.drawer_id === entry.drawer_id &&
                    current.source_identity === entry.source_identity && current.content_sha256 === entry.content_sha256 &&
                    snapshot(config).generation === (this.saved || state).generation);
                // A committed removal cannot be submitted twice. Retry just the staging step.
                if (!this.saved) this.saved = await this.publish();
                staging = true;
                const result = await cli(config, ["study-sync", "--output", state.study, "--destination", state.uploads]);
                ensure(result.schema === "cairntir.study-sync.v1" && result.wing === config.wing &&
                    result.notebook_key === key && result.generation === this.saved.generation &&
                    result.generation === snapshot(config).generation && !require("path").relative(state.uploads, result.destination));
                checkFiles(this.saved);
                staging = false;
                if (this.target && plugin.activeModal === this) {
                    try {
                        await deliver(config, this.saved, this.target);
                    } catch {
                        new Notice("Saved locally. " + retry);
                    }
                } else {
                    new Notice("Local study updated • " + config.wing + ". Use Open local NotebookLM folder to review. No upload.");
                }
            } catch {
                new Notice(staging ? "Selection saved. Local files unconfirmed. Retry before sharing." :
                    "Study selection unconfirmed. Refresh the project and reopen the current memory.");
            } finally {
                plugin.syncing = false;
                if (plugin.activeModal === this) {
                    if (staging) this.confirm.setButtonText("Retry local files").setDisabled(false);
                    else this.close();
                }
            }
        }

        onClose() {
            this.contentEl.empty();
            if (plugin.activeModal === this) plugin.activeModal = null;
        }
    }

    async function review(action) {
        if (busy()) return new Notice("Finish the current workspace action first.");
        try {
            const config = plugin.configuration();
            const entry = await active(config, action);
            const state = snapshot(config);
            if (busy()) return;
            if (action === "remove" && !state.sources.some(row =>
                row.category === category && row.selected.includes(entry.source_identity))) {
                return new Notice("This memory is not selected in Projects.");
            }
            const stale = await obsolete(config, state);
            if (busy() || plugin.app.workspace.getActiveFile()?.path !== entry.note) return;
            if (stale.length && (action !== "remove" || stale.some(row => row.category !== category))) {
                return staleNotice(stale);
            }
            const others = stale.filter(row => row.identity !== entry.source_identity);
            let target;
            plugin.syncing = true;
            try {
                target = await destination(config);
            } catch {
                target = undefined;
            } finally {
                plugin.syncing = false;
            }
            if (busy() || plugin.app.workspace.getActiveFile()?.path !== entry.note) return;
            plugin.activeModal = new StudyReview(config, entry, action, state, others, target);
            plugin.activeModal.open();
        } catch {
            new Notice("Open a current memory in the selected project and check the local study folder.");
        }
    }

    plugin.addCommand({ id: "study-connect", name: "Connect and sync personal NotebookLM via Flyposter",
        callback: () => notebook("connect") });
    plugin.addCommand({ id: "study-sync", name: "Sync personal NotebookLM now via Flyposter",
        callback: () => notebook("sync") });
    plugin.addCommand({ id: "study-disconnect", name: "Disconnect personal NotebookLM",
        callback: () => notebook("disconnect") });
    plugin.addCommand({ id: "study-add", name: "Add current memory to local NotebookLM study",
        callback: () => review("add") });
    plugin.addCommand({ id: "study-remove", name: "Remove selected memory from local NotebookLM study",
        callback: () => review("remove") });
    plugin.addCommand({ id: "study-open", name: "Open local NotebookLM folder", callback: async () => {
        if (busy()) return new Notice("Finish the current workspace action first.");
        try {
            const config = plugin.configuration();
            const state = snapshot(config);
            const stale = await obsolete(config, state);
            if (busy()) return;
            if (stale.length) return staleNotice(stale);
            checkFiles(state);
            ensure(await require("electron").shell.openPath(state.uploads) === "");
        } catch {
            new Notice("Study files or selected memories are unavailable. Refresh the workspace and check the selection.");
        }
    } });
}

class CairntirSettings extends PluginSettingTab {
    constructor(app, plugin) {
        super(app, plugin);
        this.plugin = plugin;
    }

    display() {
        this.containerEl.empty();
        const fields = [
            ["pythonExecutable", "Python executable", "Full path to the Python environment containing Cairntir."],
            ["cairntirHome", "Cairntir home", "Explicit store directory. Use a disposable store for the first pilot."],
            ["wing", "Wing", "The project wing to project into this vault."]
        ];
        for (const [key, name, description] of fields) {
            new Setting(this.containerEl).setName(name).setDesc(description).addText((text) => {
                text.setValue(this.plugin.settings[key]).onChange(async (value) => {
                    this.plugin.settings[key] = value;
                    try {
                        await this.plugin.saveData(this.plugin.settings);
                    } catch {
                        new Notice("Could not save Cairntir settings. Check vault permissions and retry.");
                    }
                });
            });
        }
    }
}

module.exports = class CairntirWorkspace extends Plugin {
    async onload() {
        this.settings = { ...DEFAULTS, ...await this.loadData() };
        this.syncing = false;
        this.activeModal = null;
        this.unloaded = false;
        this.addSettingTab(new CairntirSettings(this.app, this));
        this.addCommand({
            id: "refresh-workspace",
            name: "Refresh workspace",
            callback: () => this.refreshWorkspace()
        });
        this.addCommand({
            id: "propose-correction",
            name: "Correct current memory",
            callback: () => this.proposeCorrection()
        });
        this.addCommand({ id: "open-question", name: "Open question", callback: () => this.proposeQuestion("open") });
        this.addCommand({ id: "resolve-question", name: "Resolve question", callback: () => this.proposeQuestion("resolve") });
        this.addCommand({ id: "show-question-register", name: "Show question register", callback: () => this.showQuestionRegister() });
        installCuration(this);
    }

    async readQuestionWorkspace(config) {
        const workspace = JSON.parse(await this.app.vault.adapter.read(WORKSPACE));
        if (!workspace || workspace.schema !== "cairntir.obsidian-workspace.v1" ||
            workspace.wing !== config.wing || !Array.isArray(workspace.drawers)) {
            throw new Error("The workspace does not match this wing. Refresh and reopen the form.");
        }
        return workspace;
    }

    async readQuestionRegister(config) {
        const register = JSON.parse(await this.app.vault.adapter.read("cairntir-sync/questions.json"));
        if (!register || register.schema !== "cairntir.question-register.v1" ||
            register.wing !== config.wing || !Array.isArray(register.questions)) {
            throw new Error("The question register does not match this wing. Refresh the workspace.");
        }
        const seen = new Set();
        for (const entry of register.questions) {
            if (!entry || typeof entry.question_id !== "string" || !UUID.test(entry.question_id) ||
                seen.has(entry.question_id) || !Number.isSafeInteger(entry.drawer_id) || entry.drawer_id <= 0 ||
                typeof entry.content !== "string" || typeof entry.content_sha256 !== "string" ||
                createHash("sha256").update(entry.content, "utf8").digest("hex") !== entry.content_sha256 ||
                !["open", "resolved", "legacy_superseded_unverified"].includes(entry.status)) {
                throw new Error("The question register is invalid. Refresh before submitting a resolution.");
            }
            seen.add(entry.question_id);
        }
        return register;
    }

    async proposeQuestion(operation) {
        try {
            const config = this.configuration();
            const workspace = await this.readQuestionWorkspace(config);
            const questions = operation === "resolve" ?
                (await this.readQuestionRegister(config)).questions.filter(entry => entry.status === "open") : [];
            if (operation === "resolve" && !questions.length) throw new Error("No open question is available. Refresh the workspace.");
            const active = this.app.workspace.getActiveFile();
            const selected = questions.find(entry => active &&
                active.path === "cairntir-sync/memory/drawer-" + entry.drawer_id + ".md") || questions[0];
            if (this.activeModal) this.activeModal.close();
            this.activeModal = new QuestionModal(this, operation, config, workspace, questions, selected);
            this.activeModal.open();
        } catch (error) {
            new Notice(error.message);
        }
    }

    async showQuestionRegister() {
        try {
            const config = this.configuration();
            await this.readQuestionRegister(config);
            await this.app.workspace.openLinkText("cairntir-sync/questions.md", "", false);
        } catch (error) {
            new Notice(error.message);
        }
    }

    configuration() {
        const config = {};
        for (const key of Object.keys(DEFAULTS)) {
            if (typeof this.settings[key] !== "string" || !this.settings[key].trim()) {
                throw new Error("Configure Python executable, Cairntir home and wing in the Cairntir settings first.");
            }
            config[key] = this.settings[key].trim();
        }
        if (!(this.app.vault.adapter instanceof FileSystemAdapter)) {
            throw new Error("Cairntir requires a local desktop vault.");
        }
        return config;
    }

    async sync(config) {
        if (this.syncing) throw new Error("A sync is already running. Wait, then retry.");
        this.syncing = true;
        try {
            return await new Promise((resolve, reject) => {
                this.syncProcess = execFile(
                    config.pythonExecutable,
                    ["-m", "cairntir", "obsidian-sync", this.app.vault.adapter.getBasePath(), "--wing", config.wing],
                    {
                        env: { ...process.env, CAIRNTIR_HOME: config.cairntirHome, PYTHONUTF8: "1" },
                        windowsHide: true,
                        timeout: 120000,
                        maxBuffer: 4 * 1024 * 1024,
                        shell: false
                    },
                    (error, stdout) => {
                        if (error && !(error.code === 1 && error.killed === false && !error.signal)) {
                            reject(new Error("Cairntir sync failed. Check the configured Python environment, then retry refresh. Queued requests are retained."));
                            return;
                        }
                        try {
                            const report = JSON.parse(stdout);
                            if (report.schema !== "cairntir.obsidian-sync.v1" ||
                                report.wing !== config.wing || !Array.isArray(report.results) ||
                                !report.projection || !["complete", "error"].includes(report.projection.status) ||
                                !report.results.every((result) => result && typeof result.file === "string" &&
                                    ["committed", "rejected"].includes(result.status))) {
                                throw new Error("Invalid sync report");
                            }
                            resolve(report);
                        } catch {
                            reject(new Error("Cairntir returned an invalid sync report. Check the backend version and retry refresh. Queued requests are retained."));
                        }
                    }
                );
            });
        } finally {
            this.syncing = false;
            this.syncProcess = null;
        }
    }

    async refreshWorkspace() {
        try {
            const report = await this.sync(this.configuration());
            const committed = report.results.filter((result) => committedReceipt(result) || questionReceipt(result));
            const unconfirmed = report.results.length - committed.length;
            const receiptErrors = committed.some((result) => result.receipt_written === false);
            let message = report.projection.status === "complete" ? "Cairntir workspace refreshed." : "Cairntir workspace refresh failed.";
            const corrections = committed.filter(result => committedReceipt(result)).length;
            if (corrections) message += " " + corrections + " correction(s) saved.";
            if (committed.length > corrections) message += " " + (committed.length - corrections) + " question request(s) saved.";
            if (unconfirmed) message += " " + unconfirmed + " request(s) unconfirmed or rejected; review the sync report and retry.";
            if (receiptErrors) message += " Receipt writing failed; requests retained. Retry refresh.";
            if (report.projection.status === "error") message += " " + explain(report.projection.error) + " Retry refresh.";
            new Notice(message);
            return report;
        } catch (error) {
            new Notice(error.message);
            return null;
        }
    }

    async readEntry(note, config, action = "correct") {
        let manifest;
        try {
            manifest = JSON.parse(await this.app.vault.adapter.read(WORKSPACE));
        } catch {
            throw new Error("Cannot read the Cairntir workspace manifest. Run Refresh workspace first.");
        }
        if (!manifest || manifest.schema !== "cairntir.obsidian-workspace.v1" ||
            manifest.wing !== config.wing || !Array.isArray(manifest.drawers)) {
            throw new Error("The workspace does not match the configured wing. Run Refresh workspace first.");
        }
        const matches = manifest.drawers.filter((entry) => entry && entry.note === note);
        const entry = matches.length === 1 ? matches[0] : null;
        // Removing a selection preserves the earlier memory, even after correction.
        if (!entry || (entry.current !== true && !(action === "remove" && entry.current === false)) ||
            (action === "correct" && entry.editable !== true) ||
            entry.wing !== config.wing || !Number.isSafeInteger(entry.drawer_id) || entry.drawer_id <= 0 ||
            typeof entry.source_identity !== "string" || !UUID.test(entry.source_identity) ||
            typeof entry.content !== "string" || typeof entry.content_sha256 !== "string" ||
            !/^[0-9a-f]{64}$/.test(entry.content_sha256) ||
            createHash("sha256").update(entry.content, "utf8").digest("hex") !== entry.content_sha256) {
            throw new Error("Select one current, editable Cairntir memory in this wing. Refresh the workspace if it is stale.");
        }
        return entry;
    }

    async proposeCorrection() {
        try {
            const config = this.configuration();
            const file = this.app.workspace.getActiveFile();
            if (!file) throw new Error("Open a current Cairntir memory before proposing a correction.");
            const entry = await this.readEntry(file.path, config);
            if (this.activeModal) this.activeModal.close();
            this.activeModal = new CorrectionModal(this, entry, config);
            this.activeModal.open();
        } catch (error) {
            new Notice(error.message);
        }
    }

    async queueCorrection(entry, content, config) {
        const id = randomUUID();
        const file = OUTBOX + "/" + id + ".json";
        const request = {
            schema: "cairntir.obsidian-correction.v1",
            request_id: id,
            wing: config.wing,
            source_drawer_id: entry.drawer_id,
            source_identity: entry.source_identity,
            source_sha256: entry.content_sha256,
            content
        };
        try {
            if (!await this.app.vault.adapter.exists(OUTBOX)) await this.app.vault.createFolder(OUTBOX);
            await this.app.vault.create(file, JSON.stringify(request, null, 2) + "\n");
        } catch {
            throw new Error("Could not queue the correction. Check vault permissions and retry; the original memory is unchanged.");
        }
        return { id, file, request };
    }

    onunload() {
        this.unloaded = true;
        if (this.activeModal) this.activeModal.close();
        if (this.syncProcess) this.syncProcess.kill();
    }
};
