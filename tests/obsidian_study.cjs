"use strict";
// The host is simulated. The real CLI opens only a new throwaway Cairntir database.
const test = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const os = require("node:os");
const { createHash } = require("node:crypto");
const { execFile, execFileSync } = require("node:child_process");
const { runInNewContext } = require("node:vm");

test("local study refuses stale reviews and stages only verified selections", async t => {
    const base = fs.realpathSync(os.tmpdir());
    const dir = fs.mkdtempSync(path.join(base, "test_curate-"));
    t.after(() => {
        assert.equal(path.dirname(fs.realpathSync(dir)), base);
        assert(path.basename(dir).startsWith("test_curate-"));
        fs.rmSync(dir, { recursive: true });
    });
    const wing = "test-curation", category = "projects";
    const config = {wing, cairntirHome: path.join(dir, "home"),
        pythonExecutable: process.env.CAIRNTIR_TEST_PYTHON || path.resolve(__dirname, "../.venv",
            process.platform === "win32" ? "Scripts/python.exe" : "bin/python") };
    const notebooks = path.join(config.cairntirHome, "notebooks");
    const env = { ...process.env, CAIRNTIR_HOME: config.cairntirHome, HF_HUB_OFFLINE: "1",
        CAIRNTIR_FLYPOSTER_HOME: path.join(dir, "fake-browser"),
        CAIRNTIR_DISABLE_UPDATE_CHECK: "1", CAIRNTIR_DISABLE_AUTOREGISTER: "1",
        PYTHONUTF8: "1", OMP_NUM_THREADS: "1", CAIRNTIR_NOTEBOOKLM_TOKEN: "never-use" };
    fs.mkdirSync(config.cairntirHome);
    const init = [
        "import hashlib, os, json",
        "from pathlib import Path",
        "from cairntir.config import db_path",
        "from cairntir.memory.store import DrawerStore",
        "from cairntir.memory.embeddings import production_embedding_provider",
        "from cairntir.memory.taxonomy import Drawer",
        "db=db_path(create=False)",
        "assert db.parent == Path(os.environ['CAIRNTIR_HOME'])",
    ];
    const seed = [
        ...init, "assert not db.exists()",
        "with DrawerStore(db, production_embedding_provider()) as store:",
        "    d=store.add(Drawer(wing='test-curation', room='qa', content='Synthetic <markup>'))",
        "    print(json.dumps(dict(drawer_id=d.id, wing=d.wing, content=d.content,",
        "        source_identity=store.portable_identity(d.id),",
        "        content_sha256=hashlib.sha256(d.content.encode()).hexdigest())))"
    ].join("\n");
    const entry = JSON.parse(execFileSync(config.pythonExecutable, ["-I", "-B", "-c", seed], {env, windowsHide: true}));
    entry.current = true;
    entry.note = "cairntir-sync/memory/drawer-" + entry.drawer_id + ".md";
    const commands = {}, calls = [], text = [], opened = [];
    const WORKSPACE = "cairntir-sync/workspace.json";
    const manifest = {schema:"cairntir.obsidian-workspace.v1", wing, drawers:[entry]};
    let active = entry.note, fail = "";
    const notebook = "002f3de1-21ad-48ae-b49f-44b61a14db25";
    const url = "https://notebook.google.com/notebook/" + notebook;
    const remote = [];
    let linked = null, offline = false, wrongGeneration = false;
    class Modal {
        contentEl = { empty() {} };
        titleEl = { setText(s) { text.push(s); } };
        open() { this.onOpen(); }
        close() { this.onClose(); }
    }
    class Setting {
        setName(s) { text.push(s); return this; }
        setDesc(s) { text.push(s); return this; }
        addButton(callback) { callback(this); return this; }
        addText(callback) { callback(this); return this; }
        setValue() { return this; }
        onChange(callback) { this.change = callback; return this; }
        setButtonText(s) { text.push(s); return this; }
        setDisabled() {}
        setCta() { return this; }
        onClick() { return this; }
    }
    class Notice { constructor(s) { text.push(s); } }
    class FileSystemAdapter {
        getBasePath() { return dir; }
        read(file) {
            assert.equal(file, WORKSPACE);
            return JSON.stringify(manifest);
        }
    }
    class Plugin {
        constructor() {
            this.manifest = require("../addons/cairntir_obsidian/manifest.json");
            this.app = {workspace: {getActiveFile: () => ({path:active})},
                vault: {configDir: ".test-vault", adapter: new FileSystemAdapter()}};
        }
        loadData() { return config; }
        addCommand(item) { commands[item.id] = item.callback; }
        addSettingTab() {}
    }
    const script = fs.readFileSync(path.join(__dirname, "../addons/cairntir_obsidian/main.js"), "utf8");
    const context = { module: {}, process: { env },
        require(name) {
            if (name === "obsidian") return { Plugin, Modal, Notice, Setting, FileSystemAdapter, PluginSettingTab: class {} };
            if (name === "child_process") return {execFile: context.execFile};
            if (name === "electron") return {shell:{openPath(file) { opened.push(file); return ""; }}};
            assert(["fs", "path", "crypto"].includes(name));
            return require(name);
        },
        execFile(exe, args, options, cb) {
            assert.equal(options.env.CAIRNTIR_HOME, config.cairntirHome);
            assert.equal(options.env.CAIRNTIR_FLYPOSTER_HOME, env.CAIRNTIR_FLYPOSTER_HOME);
            assert.equal(exe, config.pythonExecutable);
            assert.equal(options.shell,false);
            assert(!("CAIRNTIR_NOTEBOOKLM_TOKEN" in options.env));
            assert(!args.includes("--apply") && !args.includes("--enterprise"));
            if (args[4] !== "-m") {
                // Never launch a real browser or invoke the user's external helper.
                assert.equal(args[4],path.join(dir,".test-vault","plugins","cairntir-workspace","fly_sync","sync.py"));
                const action = args[5];
                assert.equal(args[6],"--wing");
                assert.equal(args[7],wing);
                const respond = status => setImmediate(() => cb(null, JSON.stringify({
                    status, notebook_id: linked,
                    generation: status === "matched" ? (wrongGeneration ? "0".repeat(64) : generation()) : undefined,
                })));
                if (action === "status") return respond(linked ? "connected":"disconnected");
                remote.push(action);
                assert.equal(options.timeout,720000);
                if (action !== "disconnect") assert.equal(args[args.indexOf("--generation")+1],generation());
                if (action === "connect") {
                    assert(!linked);
                    const dest = args[args.indexOf("--notebook")+1];
                    assert([url,url.replace("notebook.","notebooklm.")].includes(dest));
                    linked = notebook;
                } else {
                    assert(linked && args[args.indexOf("--expected-notebook")+1] === linked);
                    if (action === "disconnect") { linked = null; return respond("disconnected"); }
                    assert.equal(action,"sync");
                }
                if (offline) return setImmediate(() => cb(new Error("offline"), '<malicious>'));
                return respond("matched");
            }
            calls.push(Array.from(args));
            if (fail && args.includes(fail)) {
                setImmediate(() => cb(new Error("<malicious stderr>"),"<malicious stdout>"));
                return {};
            }
            return execFile(exe, args, options, cb);
        }
    };
    runInNewContext(script, context);
    const plugin = new context.module.exports();
    await plugin.onload();
    const start = async (cmd = "study-add") => {
        await commands[cmd]();
        assert(plugin.activeModal, text.at(-1));
        return plugin.activeModal;
    };
    const check = () => assert.match(text.at(-1), /Local study updated/);
    const study = path.join(notebooks, wing, "study");
    const uploads = path.join(notebooks, wing, "uploads");
    const current = path.join(study, "CURRENT.json");
    const generation = () => JSON.parse(fs.readFileSync(current)).generation;
    const selected = () => JSON.parse(fs.readFileSync(path.join(study, "generations",
        generation(), "manifest.json"))).sources.find(s => s.category === category).selected;
    const reconfigured = await start();
    plugin.settings.cairntirHome = path.join(dir, "other-store");
    await reconfigured.submit();
    assert.equal(calls.length, 0);
    plugin.settings.cairntirHome = config.cairntirHome;
    const stale = await start();
    assert(text.some(s => s.includes("cited history") && s.includes("Nothing is uploaded")));
    stale.close();
    await stale.submit();
    const switched = await start();
    active = "unrelated.md";
    await switched.submit();
    active = entry.note;
    const changed = await start();
    const altered = "Changed in vault";
    manifest.drawers = [{...entry, content:altered, content_sha256: createHash("sha256").update(altered).digest("hex")}];
    await changed.submit();
    assert.equal(calls.length, 0);
    await (await start()).submit(); // The UI is consistent but the store hash differs.
    assert.equal(calls.length, 1);
    assert(!fs.existsSync(current));
    manifest.drawers = [entry];
    fail = "study-sync";
    await (await start()).submit();
    assert.match(text.at(-2), /Selection saved/);
    assert.equal(text.at(-1), "Retry local files");
    assert.deepEqual(selected(), [entry.source_identity]);
    assert(!calls[1].includes("--expected-generation"));
    await commands["study-open"]();
    assert.equal(opened.length, 0);
    fail = "";
    const before = generation();
    await plugin.activeModal.submit();
    check();
    assert(calls[3].includes("study-sync"));
    await commands["study-sync"]();
    const cancelled = await start("study-connect");
    assert(text.some(s => s.includes("cited history") && s.includes("replace earlier sources") &&
        s.includes("signed-in Google account")));
    for (const value of [url.replace("google.","google.example."),url+"?authuser=1",
            url.replace("https:","http:"),url.replace(notebook,"bad"),url+"#fragment"]) {
        cancelled.input.change(value);
        await cancelled.submit();
        assert.equal(plugin.activeModal,cancelled);
    }
    cancelled.input.change(url);
    cancelled.close();
    await cancelled.submit();
    assert.deepEqual(remote,[], "no cloud operation without opt-in");
    const changedSettings = await start("study-connect");
    changedSettings.input.change(url);
    plugin.settings.pythonExecutable = path.join(dir, "other-python");
    await changedSettings.submit();
    assert.deepEqual(remote,[], "changing settings invalidates the reviewed connection");
    plugin.settings.pythonExecutable = config.pythonExecutable;
    const connect = await start("study-connect");
    connect.input.change(url + "?addSource=true");
    offline = true;
    await connect.submit();
    assert.match(text.at(-1),/Automatic sync is connected.*sync unconfirmed.*Disconnect personal NotebookLM/);
    assert.deepEqual(remote,["connect"]);
    offline = false;
    await commands["study-sync"]();
    assert.match(text.at(-1), /matched all four/);
    assert.equal(calls.length,4,"retry does not repeat curation");
    await commands["study-connect"]();
    assert(!plugin.activeModal, "a connected notebook cannot be silently replaced");
    const approved = await start();
    assert(text.includes("Add and sync"));
    await Promise.all([approved.submit(), approved.submit()]);
    assert.match(text.at(-1), /matched all four/);
    assert.deepEqual(remote,["connect","sync","sync"]);
    assert.equal(calls.length, 6);
    assert.equal(generation(), before);
    assert(calls[4].includes(before));
    await commands["study-open"]();
    assert.deepEqual(opened, [uploads]);
    const removal = await start("study-remove");
    const prior = fs.readFileSync(current);
    fs.writeFileSync(current, JSON.stringify({schema:"cairntir.study-current.v1",generation:"0".repeat(64)}));
    await removal.submit();
    assert.equal(calls.length,6);
    fs.writeFileSync(current, prior);
    const correction = [...init, "assert db.is_file()",
        "with DrawerStore(db, production_embedding_provider()) as store:",
        "    store.add(Drawer(wing='test-curation', room='qa', content='Correction', supersedes_id=" + entry.drawer_id + "))",
        "    assert store.has_export_successor(" + entry.drawer_id + ")"
    ].join("\n");
    execFileSync(config.pythonExecutable, ["-I", "-B", "-c", correction], {env, windowsHide: true});
    entry.current = false;
    await commands["study-sync"]();
    assert.equal(remote.length,3,"stale selection held locally");
    await commands["study-open"]();
    assert.equal(opened.length, 1, "blocked folder with superseded selection");
    assert(text.at(-1).includes("#" + entry.drawer_id));
    manifest.drawers = [];
    await commands["study-open"]();
    assert.equal(opened.length, 1, "blocked folder with missing selection");
    manifest.drawers = [entry];
    await commands["study-add"]();
    assert(!plugin.activeModal);
    fail = "study-sync";
    await (await start("study-remove")).submit();
    assert.match(text.at(-2), /Selection saved/);
    assert.equal(text.at(-1), "Retry local files");
    fail = "";
    assert.equal(remote.length,3,"no upload while staging failed");
    offline = true;
    await plugin.activeModal.submit();
    assert.match(text.at(-1), /Saved locally.*sync unconfirmed/);
    offline = false;
    await commands["study-sync"]();
    assert.deepEqual(remote,["connect","sync","sync","sync","sync"]);
    await commands["study-disconnect"]();
    assert(!linked);
    assert.deepEqual(selected(),[]);
    assert.notEqual(generation(),before);
    assert(calls[6].includes(before) && calls[6].includes(entry.source_identity) &&
        calls[6].includes(entry.content_sha256) && calls[6].includes("remove"));
    assert(calls[8].includes("study-sync"));
    assert.equal(calls.filter(args => args.includes("remove")).length,1);
    await commands["study-add"]();
    await commands["study-remove"]();
    assert(!plugin.activeModal, "no re-add of superseded memory or removal of unselected memory");
    assert.equal(calls.length, 9);
    await commands["study-open"]();
    assert.deepEqual(opened,[uploads,uploads]);
    const many = [...init, "assert db.is_file()",
        "with DrawerStore(db, production_embedding_provider()) as store:",
        "    rows=[]",
        "    for name in ('First version', 'Another version', 'Still current'):",
        "        d=store.add(Drawer(wing='test-curation', room='qa', content=name))",
        "        rows.append(dict(drawer_id=d.id, wing=d.wing, content=d.content,",
        "            source_identity=store.portable_identity(d.id),",
        "            content_sha256=hashlib.sha256(d.content.encode()).hexdigest()))",
        "    print(json.dumps(rows))"
    ].join("\n");
    const batch = JSON.parse(execFileSync(config.pythonExecutable, ["-I", "-B", "-c", many], {env, windowsHide: true}));
    const fresh = batch.pop();
    for (const row of batch) {
        row.note = "cairntir-sync/memory/drawer-" + row.drawer_id + ".md";
        row.current = true;
        active = row.note;
        manifest.drawers.push(row);
        await (await start()).submit();
        check();
    }
    assert.equal(selected().length, 2);
    const correctBoth = [...init, "assert db.is_file()",
        "with DrawerStore(db, production_embedding_provider()) as store:",
        ...batch.map(row => "    store.add(Drawer(wing='test-curation', room='qa', content='Correction " +
            row.drawer_id + "', supersedes_id=" + row.drawer_id + "))")
    ].join("\n");
    execFileSync(config.pythonExecutable, ["-I", "-B", "-c", correctBoth], {env, windowsHide: true});
    batch.forEach(row => row.current = false);
    const count = calls.length;
    const outdated = await start("study-remove");
    assert(text.some(s => s.startsWith("#" + batch[0].drawer_id + ".")));
    assert(text.includes("Remove 2 locally"));
    batch[0].current = true;
    await outdated.submit();
    assert.equal(calls.length, count, "review must match the exact batch at submit");
    batch[0].current = false;
    await (await start("study-remove")).submit();
    check();
    const removalArgs = calls[count];
    assert.equal(removalArgs.filter(s => s === "--also-remove").length, 1);
    assert.equal(removalArgs[removalArgs.indexOf("--also-remove") + 1], batch[0].source_identity);
    assert.deepEqual(selected(), []);
    assert.equal(remote.length,6,"disconnected changes stay local");
    await commands["study-connect"]();
    assert(!plugin.activeModal, "an empty collection cannot be connected");
    assert.match(text.at(-1), /Add a memory/);
    fresh.note = "cairntir-sync/memory/drawer-" + fresh.drawer_id + ".md";
    fresh.current = true;
    active = fresh.note;
    manifest.drawers.push(fresh);
    await (await start()).submit();
    check();
    const reconnect = await start("study-connect");
    reconnect.input.change(url.replace("notebook.","notebooklm."));
    await reconnect.submit();
    assert.equal(linked,notebook);
    wrongGeneration = true;
    await commands["study-sync"]();
    assert.match(text.at(-1), /sync unconfirmed/);
    wrongGeneration = false;
    const file = fs.readdirSync(uploads).find(name=>name.startsWith("projects-"));
    fs.appendFileSync(path.join(uploads,file),"tampered");
    await commands["study-open"]();
    assert.equal(opened.length,2);
    await commands["study-sync"]();
    assert.equal(remote.length,8,"damaged files are never sent");
    await commands["study-disconnect"]();
    assert(!linked,"disconnect still works if staging is damaged");
    assert(!text.join(" ").includes("<"));
    plugin.onunload();
});
