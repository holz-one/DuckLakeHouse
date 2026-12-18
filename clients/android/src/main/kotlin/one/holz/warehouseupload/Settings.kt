package one.holz.warehouseupload

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** A project of the Warehouse. [folder] is where its files go, such as default/personal. */
data class Project(val id: String, val name: String, val folder: String)

/** What the app keeps. The API key is encrypted with a key that never leaves the phone's keystore. */
class Settings(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences("settings", Context.MODE_PRIVATE)

    var server: String?
        get() = prefs.getString("server", null)
        set(value) = prefs.edit().putString("server", value).apply()

    var apiKey: String?
        get() = prefs.getString("api_key", null)?.let { runCatching { decrypt(it) }.getOrNull() }
        set(value) = prefs.edit().putString("api_key", value?.let { encrypt(it) }).apply()

    val connected get() = server != null

    /** The project files go to, and its folder in the Warehouse, such as default/personal. */
    val project: Project
        get() = Project(prefs.getString("project", null) ?: "personal", prefs.getString("project_name", null) ?: "Personal",
                        prefs.getString("project_folder", null) ?: "default/personal")

    fun setProject(project: Project) = prefs.edit().putString("project", project.id).putString("project_name", project.name)
        .putString("project_folder", project.folder).apply()

    /** The projects as the server gave them last, for when it can't be reached. */
    var projects: String?
        get() = prefs.getString("projects", null)
        set(value) = prefs.edit().putString("projects", value).apply()

    /** A folder in the project for chosen and shared files. Empty for the project's own folder. */
    var folder: String
        get() = prefs.getString("subfolder", null) ?: ""
        set(value) = prefs.edit().putString("subfolder", value).apply()

    /** Where a file goes: the project's folder, the folder in it, and the file's name. */
    fun destination(inside: String) = listOf(project.folder, Files.safeFolder(inside)).filter { it.isNotEmpty() }.joinToString("/")

    var autoBackup: Boolean
        get() = prefs.getBoolean("auto_backup", false)
        set(value) = prefs.edit().putBoolean("auto_backup", value).apply()

    /** A folder in the project for photos and videos. */
    var autoFolder: String
        get() = prefs.getString("auto_subfolder", null) ?: "phone"
        set(value) = prefs.edit().putString("auto_subfolder", value).apply()

    var wifiOnly: Boolean
        get() = prefs.getBoolean("wifi_only", true)
        set(value) = prefs.edit().putBoolean("wifi_only", value).apply()

    /** The newest photo or video that is already in the queue, per collection. */
    fun lastMedia(collection: String) = prefs.getLong("last_$collection", -1)
    fun setLastMedia(collection: String, id: Long) = prefs.edit().putLong("last_$collection", id).apply()

    fun forget() {
        prefs.edit().clear().apply()
        runCatching { keyStore().deleteEntry(ALIAS) }
    }

    private fun keyStore() = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }

    private fun secret(): SecretKey {
        (keyStore().getKey(ALIAS, null) as SecretKey?)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(
            KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .build()
        )
        return generator.generateKey()
    }

    private fun encrypt(text: String): String {
        val cipher = Cipher.getInstance("AES/GCM/NoPadding").apply { init(Cipher.ENCRYPT_MODE, secret()) }
        return Base64.encodeToString(cipher.iv + cipher.doFinal(text.toByteArray()), Base64.NO_WRAP)
    }

    private fun decrypt(stored: String): String {
        val data = Base64.decode(stored, Base64.NO_WRAP)
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, secret(), GCMParameterSpec(128, data, 0, 12))
        return String(cipher.doFinal(data, 12, data.size - 12))
    }

    private companion object {
        const val ALIAS = "warehouse-api-key"
    }
}
