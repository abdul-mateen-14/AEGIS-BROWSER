#!/usr/bin/env python3
"""Apply the Aegis ID session persistence (wave 191) to AegisIdManager.java
with STRING anchors instead of patch hunks.

Why this exists: the 191 lap failed on CI twice at
'AegisIdManager.java:58 patch does not apply' while the same patch applied
green locally on the byte-verified banked state, the banked manager dump
matched the anchors exactly, AND `patch --fuzz=3` also failed. Git/patch
hunk matching loses to whatever subtle divergence CI has; string anchors
do not. Idempotent: if KEY_SESSION_BLOB is already present, it is a no-op.

Usage: apply_191_manager.py <chromium_src_dir>
"""
import sys

SRC = sys.argv[1] if len(sys.argv) > 1 else "."
PATH = (SRC + "/chrome/android/java/src/org/chromium/chrome/browser/"
        "aegis/AegisIdManager.java")

text = open(PATH, encoding="utf-8").read()
if "KEY_SESSION_BLOB" in text:
    print("apply_191_manager: already applied - nothing to do")
    sys.exit(0)

m = text


def rep(old, new):
    global m
    if old not in m:
        print(f"apply_191_manager: ANCHOR MISSING: {old[:70]!r}")
        sys.exit(1)
    m = m.replace(old, new, 1)


rep("import android.os.Looper;\n",
    "import android.os.Looper;\n"
    "import android.security.keystore.KeyGenParameterSpec;\n"
    "import android.security.keystore.KeyProperties;\n"
    "import android.util.Base64;\n"
    "import java.nio.charset.StandardCharsets;\n"
    "import java.security.KeyStore;\n"
    "import javax.crypto.Cipher;\n"
    "import javax.crypto.KeyGenerator;\n"
    "import javax.crypto.SecretKey;\n"
    "import javax.crypto.spec.GCMParameterSpec;\n")
rep('    private static final String KEY_SIGNED_IN = "aegis_id_signed_in";\n',
    '    private static final String KEY_SIGNED_IN = "aegis_id_signed_in";\n'
    '    private static final String KEY_SESSION_BLOB = "aegis_id_session_blob";\n'
    '    private static final String KEYSTORE_ALIAS = "aegis_id_session_key";\n')
rep("        mDeviceName = sanitizeDeviceName(Build.MODEL);\n    }\n",
    "        mDeviceName = sanitizeDeviceName(Build.MODEL);\n"
    "        // AEGIS (patch 191): unseal the persisted session (tokens +\n"
    "        // vault key) so sync resumes across restarts without a new\n"
    "        // sign-in; the keystore key is non-exportable.\n"
    "        if (isSignedIn()) restoreSession();\n"
    "    }\n")
rep("        mPrefs.edit().putString(KEY_EMAIL, email).putBoolean(KEY_SIGNED_IN, true).apply();\n"
    "        return email;\n",
    "        mPrefs.edit().putString(KEY_EMAIL, email).putBoolean(KEY_SIGNED_IN, true).apply();\n"
    "        persistSession();\n"
    "        return email;\n")
rep("    private void adopt(AegisSyncClient client) {\n"
    "        mAccessToken = client.accessToken();\n"
    "        mRefreshToken = client.refreshToken();\n"
    "    }\n",
    "    private void adopt(AegisSyncClient client) {\n"
    "        mAccessToken = client.accessToken();\n"
    "        mRefreshToken = client.refreshToken();\n"
    "        persistSession();\n"
    "    }\n")

# the big block: replace clearSession with the persistence methods + a
# clearSession that also drops the blob
old_clear = ("    private void clearSession() {\n"
             "        mAccessToken = null;\n"
             "        mRefreshToken = null;\n"
             "        mVaultKey = null;\n"
             "        mPrefs.edit().putBoolean(KEY_SIGNED_IN, false).remove(KEY_EMAIL).apply();\n"
             "    }\n")
new_block = (
    "    // --- session persistence (patch 191) ---------------------------------\n"
    "    // Seals {refresh, access, vaultKey} into one prefs blob under an\n"
    "    // AndroidKeyStore AES-GCM key (non-exportable, device-bound).\n"
    "    private SecretKey sessionKey() {\n"
    "        try {\n"
    "            KeyStore ks = KeyStore.getInstance(\"AndroidKeyStore\");\n"
    "            ks.load(null);\n"
    "            java.security.Key existing = ks.getKey(KEYSTORE_ALIAS, null);\n"
    "            if (existing instanceof SecretKey) return (SecretKey) existing;\n"
    "            KeyGenerator kg = KeyGenerator.getInstance(\n"
    "                    KeyProperties.KEY_ALGORITHM_AES, \"AndroidKeyStore\");\n"
    "            kg.init(new KeyGenParameterSpec.Builder(KEYSTORE_ALIAS,\n"
    "                    KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)\n"
    "                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)\n"
    "                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)\n"
    "                    .setKeySize(256)\n"
    "                    .build());\n"
    "            return kg.generateKey();\n"
    "        } catch (Exception e) {\n"
    "            return null; // keystore unavailable - session stays volatile\n"
    "        }\n"
    "    }\n"
    "\n"
    "    private void persistSession() {\n"
    "        if (mRefreshToken == null || mAccessToken == null) return;\n"
    "        SecretKey key = sessionKey();\n"
    "        if (key == null) return;\n"
    "        try {\n"
    "            JSONObject j = new JSONObject()\n"
    "                    .put(\"rt\", mRefreshToken)\n"
    "                    .put(\"at\", mAccessToken)\n"
    "                    .put(\"vk\", mVaultKey == null ? \"\" : AegisCrypto.b64(mVaultKey));\n"
    "            byte[] plain = j.toString().getBytes(StandardCharsets.UTF_8);\n"
    "            Cipher c = Cipher.getInstance(\"AES/GCM/NoPadding\");\n"
    "            c.init(Cipher.ENCRYPT_MODE, key);\n"
    "            byte[] iv = c.getIV();\n"
    "            byte[] ct = c.doFinal(plain);\n"
    "            byte[] blob = new byte[iv.length + ct.length];\n"
    "            System.arraycopy(iv, 0, blob, 0, iv.length);\n"
    "            System.arraycopy(ct, 0, blob, iv.length, ct.length);\n"
    "            mPrefs.edit().putString(KEY_SESSION_BLOB,\n"
    "                    Base64.encodeToString(blob, Base64.NO_WRAP)).apply();\n"
    "        } catch (Exception e) {\n"
    "            // best-effort: the volatile session keeps working either way\n"
    "        }\n"
    "    }\n"
    "\n"
    "    private void restoreSession() {\n"
    "        String blob = mPrefs.getString(KEY_SESSION_BLOB, \"\");\n"
    "        SecretKey key = sessionKey();\n"
    "        if (blob.isEmpty() || key == null) return;\n"
    "        try {\n"
    "            byte[] raw = Base64.decode(blob, Base64.NO_WRAP);\n"
    "            Cipher c = Cipher.getInstance(\"AES/GCM/NoPadding\");\n"
    "            c.init(Cipher.DECRYPT_MODE, key, new GCMParameterSpec(128, raw, 0, 12));\n"
    "            JSONObject j = new JSONObject(new String(\n"
    "                    c.doFinal(raw, 12, raw.length - 12), StandardCharsets.UTF_8));\n"
    "            mRefreshToken = j.getString(\"rt\");\n"
    "            mAccessToken = j.getString(\"at\");\n"
    "            String vk = j.optString(\"vk\", \"\");\n"
    "            if (!vk.isEmpty()) mVaultKey = AegisCrypto.unb64(vk);\n"
    "            if (mClient != null) {\n"
    "                mClient.setTokens(mAccessToken, mRefreshToken);\n"
    "                if (mVaultKey != null) mClient.setVaultKey(mVaultKey);\n"
    "            }\n"
    "        } catch (Exception e) {\n"
    "            // a blob the keystore cannot open is stale - drop it so the\n"
    "            // next sign-in writes a fresh one\n"
    "            mPrefs.edit().remove(KEY_SESSION_BLOB).apply();\n"
    "        }\n"
    "    }\n"
    "\n"
    "    private void clearSession() {\n"
    "        mAccessToken = null;\n"
    "        mRefreshToken = null;\n"
    "        mVaultKey = null;\n"
    "        mPrefs.edit().putBoolean(KEY_SIGNED_IN, false).remove(KEY_EMAIL)\n"
    "                .remove(KEY_SESSION_BLOB).apply();\n"
    "    }\n")
rep(old_clear, new_block)

open(PATH, "w", encoding="utf-8").write(m)
print("apply_191_manager: session persistence applied (string anchors)")
