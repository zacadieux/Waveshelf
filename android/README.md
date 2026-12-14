# Waveshelf for Android

Kotlin app (Android 8+) that shows your Waveshelf server's web player and plays audio through
Media3/ExoPlayer in the background. See the main README's "Android app" section for installing and releasing.

Build locally (needs the Android SDK, or open this folder in Android Studio):

    ./gradlew assembleRelease

Without the signing environment variables the APK is signed with your local debug key (fine for testing).
