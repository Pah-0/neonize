package main

import (
	"testing"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCompanionReg"
	"go.mau.fi/whatsmeow/proto/waWa6"
	"go.mau.fi/whatsmeow/store"
)

func TestPairClientTypeFromIntAndroid(t *testing.T) {
	// Android pair-code registrations must send companion_platform_id=Chrome;
	// ANDROID_PHONE is a primary-device type and times out (Baileys PR #2393).
	// The Android identity comes from DeviceProps in the registration node.
	if got := pairClientTypeFromInt(10); got != whatsmeow.PairClientChrome {
		t.Fatalf("pairClientTypeFromInt(10) = %q, want %q", got, whatsmeow.PairClientChrome)
	}
}

func TestApplyAndroidDeviceProps(t *testing.T) {
	origPlatformType := store.DeviceProps.PlatformType
	origUAPlatform := store.BaseClientPayload.UserAgent.Platform
	origWebInfo := store.BaseClientPayload.WebInfo
	origVersion := store.DeviceProps.Version
	origOsVersion := store.BaseClientPayload.UserAgent.OsVersion
	origManufacturer := store.BaseClientPayload.UserAgent.Manufacturer
	origAppVersion := store.BaseClientPayload.UserAgent.AppVersion
	origCallLog := store.DeviceProps.HistorySyncConfig.SupportCallLogHistory
	origGroupHistory := store.DeviceProps.HistorySyncConfig.SupportGroupHistory
	origThumbnailLimit := store.DeviceProps.HistorySyncConfig.ThumbnailSyncDaysLimit
	origRequireFullSync := store.DeviceProps.RequireFullSync
	origManusHistory := store.DeviceProps.HistorySyncConfig.SupportManusHistory
	origHatchHistory := store.DeviceProps.HistorySyncConfig.SupportHatchHistory
	defer func() {
		store.DeviceProps.PlatformType = origPlatformType
		store.BaseClientPayload.UserAgent.Platform = origUAPlatform
		store.BaseClientPayload.WebInfo = origWebInfo
		store.DeviceProps.Version = origVersion
		store.BaseClientPayload.UserAgent.OsVersion = origOsVersion
		store.BaseClientPayload.UserAgent.Manufacturer = origManufacturer
		store.BaseClientPayload.UserAgent.AppVersion = origAppVersion
		store.DeviceProps.HistorySyncConfig.SupportCallLogHistory = origCallLog
		store.DeviceProps.HistorySyncConfig.SupportGroupHistory = origGroupHistory
		store.DeviceProps.HistorySyncConfig.ThumbnailSyncDaysLimit = origThumbnailLimit
		store.DeviceProps.RequireFullSync = origRequireFullSync
		store.DeviceProps.HistorySyncConfig.SupportManusHistory = origManusHistory
		store.DeviceProps.HistorySyncConfig.SupportHatchHistory = origHatchHistory
	}()

	// Non-Android props leave the payload untouched.
	store.DeviceProps.PlatformType = waCompanionReg.DeviceProps_CHROME.Enum()
	applyAndroidDeviceProps()
	if got := store.BaseClientPayload.UserAgent.GetPlatform(); got != waWa6.ClientPayload_UserAgent_WEB {
		t.Fatalf("non-Android props changed user agent platform to %v", got)
	}
	if store.BaseClientPayload.WebInfo == nil {
		t.Fatalf("non-Android props cleared webInfo")
	}

	store.DeviceProps.PlatformType = waCompanionReg.DeviceProps_ANDROID_PHONE.Enum()
	applyAndroidDeviceProps()
	if got := store.BaseClientPayload.UserAgent.GetPlatform(); got != waWa6.ClientPayload_UserAgent_MACOS {
		t.Fatalf("user agent platform = %v, want MACOS", got)
	}
	if store.BaseClientPayload.WebInfo == nil {
		t.Fatalf("webInfo = nil, want WEB_BROWSER for Android (web protocol)")
	}
	if got := store.BaseClientPayload.WebInfo.GetWebSubPlatform(); got != waWa6.ClientPayload_WebInfo_WEB_BROWSER {
		t.Fatalf("webInfo webSubPlatform = %v, want WEB_BROWSER", got)
	}
	if v := store.DeviceProps.Version; v.GetPrimary() != 10 || v.GetSecondary() != 15 || v.GetTertiary() != 7 {
		t.Fatalf("device props version = %v/%v/%v, want 10/15/7", v.GetPrimary(), v.GetSecondary(), v.GetTertiary())
	}
	if store.BaseClientPayload.UserAgent.Manufacturer != nil {
		t.Fatalf("user agent manufacturer = %q, want nil (omitted)", store.BaseClientPayload.UserAgent.GetManufacturer())
	}
	if got := store.BaseClientPayload.UserAgent.AppVersion.GetTertiary(); got != 1057620564 {
		t.Fatalf("user agent appVersion tertiary = %d, want 1057620564", got)
	}
	if hsc := store.DeviceProps.HistorySyncConfig; hsc.GetSupportCallLogHistory() || hsc.GetSupportGroupHistory() || hsc.ThumbnailSyncDaysLimit != nil {
		t.Fatalf("history sync flags = callLog:%v group:%v thumbnail:%v, want false/false/nil",
			hsc.GetSupportCallLogHistory(), hsc.GetSupportGroupHistory(), hsc.ThumbnailSyncDaysLimit)
	}
	if !store.DeviceProps.GetRequireFullSync() {
		t.Fatalf("requireFullSync = false, want true (Baileys parity)")
	}
	if hsc := store.DeviceProps.HistorySyncConfig; hsc.SupportManusHistory != nil || hsc.SupportHatchHistory != nil {
		t.Fatalf("manus/hatch history flags = %v/%v, want nil (omitted)",
			hsc.GetSupportManusHistory(), hsc.GetSupportHatchHistory())
	}
}

func TestPairClientTypeFromIntUnknown(t *testing.T) {
	if got := pairClientTypeFromInt(999); got != whatsmeow.PairClientUnknown {
		t.Fatalf("pairClientTypeFromInt(999) = %q, want %q", got, whatsmeow.PairClientUnknown)
	}
	if got := pairClientTypeFromInt(3); got != whatsmeow.PairClientFirefox {
		t.Fatalf("pairClientTypeFromInt(3) = %q, want %q", got, whatsmeow.PairClientFirefox)
	}
}
