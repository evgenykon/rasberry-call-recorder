# Сборка Android-приложения (локально, Windows/Linux/macOS)
# Требуется JDK 17 и Android SDK (platform android-35, build-tools 35.0.0).
# SDK задаётся локально в android/local.properties (в репозиторий не попадает):
#   sdk.dir=C:\\Users\\<user>\\AppData\\Local\\Android\\Sdk

cd "$(dirname "$0")/android"
if [ ! -f local.properties ]; then
  echo "sdk.dir=${ANDROID_HOME:-$ANDROID_SDK_ROOT}" > local.properties
fi
gradle --no-daemon :app:assembleDebug
ls -la app/build/outputs/apk/debug/app-debug.apk
