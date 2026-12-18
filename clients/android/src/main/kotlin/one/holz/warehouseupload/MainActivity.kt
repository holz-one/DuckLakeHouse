package one.holz.warehouseupload

import android.Manifest
import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.View
import android.widget.AdapterView
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.Spinner
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import org.json.JSONArray
import org.json.JSONObject
import kotlin.concurrent.thread

class MainActivity : Activity() {
    private lateinit var settings: Settings
    private lateinit var queue: Queue
    private val handler = Handler(Looper.getMainLooper())
    private val ticker = object : Runnable {
        override fun run() {
            refresh()
            handler.postDelayed(this, 1000)
        }
    }
    /** Files shared before this phone was connected. */
    private var waitingShares: List<Uri> = emptyList()
    private var settingSwitches = false
    /** What the project list shows: the projects files can go to. */
    private var shownProjects: List<Project> = emptyList()

    private fun <T : View> v(id: Int): T = findViewById(id)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        settings = Settings(this)
        queue = Queue.get(this)
        setContentView(R.layout.main)

        v<Button>(R.id.connect).setOnClickListener {
            connect(v<EditText>(R.id.server).text.toString(), v<EditText>(R.id.key).text.toString().trim())
        }
        v<Button>(R.id.choose).setOnClickListener {
            saveFolders()
            startActivityForResult(Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE)
                .setType("*/*").putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true), REQUEST_FILES)
        }
        v<Button>(R.id.browse).setOnClickListener {
            saveFolders()
            startActivity(Intent(this, ViewerActivity::class.java))
        }
        v<Spinner>(R.id.project).onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: View?, position: Int, id: Long) {
                // Also called when the list is filled: only a change of project counts
                if (position == shownProjects.size) {
                    showProjects()
                    askForNewProject()
                } else if (position < shownProjects.size && shownProjects[position].id != settings.project.id) {
                    settings.setProject(shownProjects[position])
                }
            }

            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }
        v<Switch>(R.id.auto).setOnCheckedChangeListener { _, on ->
            if (settingSwitches) return@setOnCheckedChangeListener
            if (on) startAutoBackup() else MediaJob.stop(this)
            showSettings()
        }
        v<Switch>(R.id.wifiOnly).setOnCheckedChangeListener { _, on ->
            if (settingSwitches) return@setOnCheckedChangeListener
            settings.wifiOnly = on
            getSystemService(android.app.job.JobScheduler::class.java).cancel(UploadJob.JOB_AUTO)
            MediaJob.restore(this)
        }
        v<Button>(R.id.retry).setOnClickListener {
            queue.retryFailed()
            UploadJob.schedule(this, -1, visible = true)
            refresh()
        }
        v<Button>(R.id.clear).setOnClickListener {
            queue.clearFinished()
            refresh()
        }
        v<Button>(R.id.forget).setOnClickListener {
            AlertDialog.Builder(this)
                .setMessage("Remove the key from this phone and stop all uploads? You can also revoke the key in the console.")
                .setPositiveButton("Disconnect") { _, _ -> forget() }
                .setNegativeButton("Cancel", null)
                .show()
        }
        show()
        handleIntent(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handleIntent(intent)
    }

    override fun onResume() {
        super.onResume()
        handler.post(ticker)
        thread { MediaJob.restore(this) }
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(ticker)
        if (settings.connected) saveFolders()
    }

    private fun handleIntent(intent: Intent?) {
        when (intent?.action) {
            Intent.ACTION_SEND, Intent.ACTION_SEND_MULTIPLE -> {
                val uris = sharedFiles(intent)
                intent.action = Intent.ACTION_MAIN  // not again after turning the phone
                if (uris.isEmpty()) {
                    say("Only files can be shared with the Warehouse.")
                } else if (!settings.connected) {
                    waitingShares = uris
                    say("Connect this phone first. Then the ${uris.size} shared files are uploaded.")
                } else {
                    add(uris)
                }
            }
            Intent.ACTION_VIEW -> {
                val data = intent.data ?: return
                intent.action = Intent.ACTION_MAIN
                val server = data.getQueryParameter("server") ?: return
                val key = data.getQueryParameter("key") ?: return
                AlertDialog.Builder(this)
                    .setTitle("Connect to this server?")
                    .setMessage("$server\n\nOnly connect if this is your own server: the files you upload go there.")
                    .setPositiveButton("Connect") { _, _ -> connect(server, key) }
                    .setNegativeButton("Cancel", null)
                    .show()
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun sharedFiles(intent: Intent): List<Uri> {
        val found = linkedSetOf<Uri>()
        intent.clipData?.let { clip -> for (i in 0 until clip.itemCount) clip.getItemAt(i).uri?.let(found::add) }
        if (intent.action == Intent.ACTION_SEND) {
            (intent.getParcelableExtra<Uri>(Intent.EXTRA_STREAM))?.let(found::add)
        } else {
            intent.getParcelableArrayListExtra<Uri>(Intent.EXTRA_STREAM)?.let(found::addAll)
        }
        return found.filter { it.scheme == "content" }
    }

    @Deprecated("The framework's way, without AndroidX")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != REQUEST_FILES || resultCode != RESULT_OK || data == null) return
        val uris = buildList {
            data.clipData?.let { clip -> for (i in 0 until clip.itemCount) add(clip.getItemAt(i).uri) }
            if (isEmpty()) data.data?.let(::add)
        }
        for (uri in uris) {  // so that the upload can go on after a restart, too
            runCatching { contentResolver.takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION) }
        }
        add(uris)
    }

    /** Puts files in the queue and starts uploading them. */
    private fun add(uris: List<Uri>) {
        saveFolders()
        val folder = settings.destination(settings.folder)
        thread {
            val files = uris.map { it to "$folder/${Files.displayName(this, it)}" }
            val batch = System.currentTimeMillis()
            queue.add(batch, files, auto = false)
            UploadJob.schedule(this, batch, uris, visible = true)
            runOnUiThread {
                Toast.makeText(this, "Uploading ${uris.size} ${if (uris.size == 1) "file" else "files"} to $folder", Toast.LENGTH_SHORT).show()
                refresh()
            }
        }
        askForNotifications()
    }

    private fun connect(server: String, key: String) {
        say("Connecting…", good = true)
        v<Button>(R.id.connect).isEnabled = false
        thread {
            val problem = try {
                val address = Api.checkServer(server)
                Api(address, key).get("/warehouse/sources")
                settings.server = address
                settings.apiKey = key
                null
            } catch (e: Failed) {
                if (e.status == 401 || e.status == 403) "The server doesn't accept this key: ${e.message}" else e.message
            }
            runOnUiThread {
                v<Button>(R.id.connect).isEnabled = true
                if (problem != null) {
                    v<EditText>(R.id.server).setText(server)
                    say(problem)
                    return@runOnUiThread
                }
                v<EditText>(R.id.key).setText("")
                say(null)
                show()
                if (waitingShares.isNotEmpty()) add(waitingShares).also { waitingShares = emptyList() }
            }
        }
    }

    private fun forget() {
        UploadJob.cancelAll(this)
        MediaJob.stop(this)
        queue.clear()
        contentResolver.persistedUriPermissions.forEach {
            runCatching { contentResolver.releasePersistableUriPermission(it.uri, Intent.FLAG_GRANT_READ_URI_PERMISSION) }
        }
        settings.forget()
        ViewerActivity.forget()
        say(null)
        show()
    }

    private fun startAutoBackup() {
        val missing = MediaJob.permissions().filter { checkSelfPermission(it) != PackageManager.PERMISSION_GRANTED }
        if (!MediaJob.mayRead(this) || missing.isNotEmpty()) {
            requestPermissions(MediaJob.permissions(), REQUEST_MEDIA)
            return
        }
        saveFolders()
        thread {
            val count = MediaJob.count(this)
            runOnUiThread {
                AlertDialog.Builder(this)
                    .setTitle("Upload new photos and videos")
                    .setMessage("There are $count photos and videos on this phone already. Upload them too, or only those that come from now on?")
                    .setPositiveButton("All $count") { _, _ -> settings.autoBackup = true; showSettings(); thread { MediaJob.start(this, all = true) } }
                    .setNegativeButton("Only new ones") { _, _ -> settings.autoBackup = true; showSettings(); thread { MediaJob.start(this, all = false) } }
                    .setOnCancelListener { showSettings() }
                    .show()
                askForNotifications()
            }
        }
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, results: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, results)
        if (requestCode != REQUEST_MEDIA) return
        if (MediaJob.mayRead(this)) {
            startAutoBackup()
        } else {
            say("Without access to photos and videos, they can't be uploaded by themselves.")
            showSettings()
        }
    }

    private fun askForNotifications() {
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQUEST_NOTIFICATIONS)
        }
    }

    private fun saveFolders() {
        settings.folder = Files.safeFolder(v<EditText>(R.id.folder).text.toString())
        settings.autoFolder = Files.safeFolder(v<EditText>(R.id.autoFolder).text.toString())
    }

    /** The projects from the server, or as they were last if it can't be reached. Not 'default', which has no folder. */
    private fun loadProjects() {
        val server = settings.server ?: return
        val key = settings.apiKey
        thread {
            val list = runCatching { Api(server, key).get("/warehouse/projects").getJSONArray("projects") }.getOrNull()
            if (list != null) settings.projects = list.toString()
            runOnUiThread { if (settings.connected) showProjects() }
        }
    }

    private fun showProjects() {
        val known = runCatching { JSONArray(settings.projects ?: "[]") }.getOrDefault(JSONArray())
        val list = (0 until known.length()).map { known.getJSONObject(it) }.filter { !it.isNull("folder") }
            .map { Project(it.getString("project_id"), it.getString("name"), it.getString("folder")) }.toMutableList()
        val chosen = settings.project
        if (list.none { it.id == chosen.id }) list.add(0, chosen)
        shownProjects = list
        val adapter = ArrayAdapter(this, android.R.layout.simple_spinner_item, list.map { it.name } + "New project…")
        adapter.setDropDownViewResource(android.R.layout.simple_spinner_dropdown_item)
        v<Spinner>(R.id.project).adapter = adapter
        v<Spinner>(R.id.project).setSelection(list.indexOfFirst { it.id == chosen.id }, false)
    }

    private fun askForNewProject() {
        val name = EditText(this).apply { hint = "Name"; setSingleLine() }
        AlertDialog.Builder(this)
            .setTitle("New project")
            .setView(name)
            .setPositiveButton("Make") { _, _ -> makeProject(name.text.toString().trim()) }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun makeProject(name: String) {
        if (name.isEmpty()) return
        val server = settings.server ?: return
        val key = settings.apiKey
        thread {
            val problem = try {
                val answer = Api(server, key).post("/warehouse/projects", JSONObject().put("name", name))
                val made = answer.getJSONObject("project")
                if (made.isNull("folder")) "Files can't go to the project ${made.getString("name")}" else {
                    settings.setProject(Project(made.getString("project_id"), made.getString("name"), made.getString("folder")))
                    null
                }
            } catch (e: Failed) {
                "The project could not be made: ${e.message}"
            }
            runOnUiThread {
                say(problem)
                loadProjects()
            }
        }
    }

    private fun say(text: String?, good: Boolean = false) {
        v<TextView>(R.id.message).apply {
            this.text = text
            visibility = if (text.isNullOrEmpty()) View.GONE else View.VISIBLE
            setTextColor(getColor(if (good) R.color.muted else R.color.bad))
        }
    }

    private fun show() {
        val connected = settings.connected
        v<View>(R.id.setup).visibility = if (connected) View.GONE else View.VISIBLE
        v<View>(R.id.main).visibility = if (connected) View.VISIBLE else View.GONE
        if (!connected) return
        v<TextView>(R.id.connectedTo).text = "Connected to ${settings.server}"
        v<EditText>(R.id.folder).setText(settings.folder)
        v<EditText>(R.id.autoFolder).setText(settings.autoFolder)
        showProjects()
        loadProjects()
        showSettings()
        refresh()
    }

    private fun showSettings() {
        settingSwitches = true
        v<Switch>(R.id.auto).isChecked = settings.autoBackup
        v<Switch>(R.id.wifiOnly).isChecked = settings.wifiOnly
        settingSwitches = false
        v<View>(R.id.autoOptions).visibility = if (settings.autoBackup) View.VISIBLE else View.GONE
    }

    private fun refresh() {
        if (!settings.connected) return
        val counts = queue.counts()
        val waiting = counts[Queue.WAITING] ?: 0
        val failed = counts[Queue.FAILED] ?: 0
        val finished = counts.filterKeys { it != Queue.WAITING }.values.sum()
        v<TextView>(R.id.summary).setIfChanged(listOfNotNull(
            if (waiting > 0) "$waiting waiting" else null,
            (counts[Queue.DONE] ?: 0).takeIf { it > 0 }?.let { "$it uploaded" },
            (counts[Queue.SKIPPED] ?: 0).takeIf { it > 0 }?.let { "$it already there" },
            if (failed > 0) "$failed failed" else null,
        ).joinToString(", ").ifEmpty { "Nothing uploaded yet" })
        v<View>(R.id.retry).visibility = if (failed > 0) View.VISIBLE else View.GONE
        v<View>(R.id.clear).visibility = if (finished > 0) View.VISIBLE else View.GONE

        val list = v<LinearLayout>(R.id.list)
        val now = UploadJob.current
        val entries = queue.recent(50)
        // Rows are only changed when needed, so that the screen stays still
        while (list.childCount > entries.size) list.removeViewAt(list.childCount - 1)
        while (list.childCount < entries.size) list.addView(layoutInflater.inflate(android.R.layout.simple_list_item_2, list, false))
        for ((i, entry) in entries.withIndex()) {
            val row = list.getChildAt(i)
            row.findViewById<TextView>(android.R.id.text1).setIfChanged(entry.name)
            val state = row.findViewById<TextView>(android.R.id.text2)
            state.setIfChanged(when (entry.state) {
                Queue.DONE -> "Uploaded: ${entry.message}"
                Queue.SKIPPED -> "Already there: ${entry.message}"
                Queue.FAILED -> entry.message ?: "Failed"
                else -> if (now?.first?.id == entry.id && now.second.size > 0) {
                    val (sent, size) = now.second.sent to now.second.size
                    "${sent * 100 / size}% of ${human(size)}"
                } else if (entry.auto && settings.wifiOnly) "Waiting for Wi-Fi or a turn" else "Waiting"
            })
            state.setTextColor(getColor(when (entry.state) {
                Queue.DONE, Queue.SKIPPED -> R.color.good
                Queue.FAILED -> R.color.bad
                else -> R.color.muted
            }))
        }
    }

    private fun TextView.setIfChanged(value: CharSequence) {
        if (text.toString() != value.toString()) text = value
    }

    private fun human(n: Long): String {
        var x = n.toDouble()
        for (unit in listOf("B", "KB", "MB", "GB")) {
            if (x < 1000 || unit == "GB") return if (unit == "B" || unit == "KB") "%.0f %s".format(x, unit) else "%.1f %s".format(x, unit)
            x /= 1000
        }
        return "$n B"
    }

    private companion object {
        const val REQUEST_FILES = 1
        const val REQUEST_MEDIA = 2
        const val REQUEST_NOTIFICATIONS = 3
    }
}
