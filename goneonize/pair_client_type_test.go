package main

import (
	"testing"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCompanionReg"
	"go.mau.fi/whatsmeow/proto/waWa6"
	"go.mau.fi/whatsmeow/store"
)

func TestPairClientTypeFromIntAndroid(t *testing.T) {
	if got := pairClientTypeFromInt(10); got != whatsmeow.PairClientAndroid {
		t.Fatalf("pairClientTypeFromInt(10) = %q, want %q", got, whatsmeow.PairClientAndroid)
	}
}

func TestApplyAndroidDeviceProps(t *testing.T) {
	origPlatformType := store.DeviceProps.PlatformType
	origUAPlatform := store.BaseClientPayload.UserAgent.Platform
	origWebInfo := store.BaseClientPayload.WebInfo
	origVersion := store.DeviceProps.Version
	origOsVersion := store.BaseClientPayload.UserAgent.OsVersion
	defer func() {
		store.DeviceProps.PlatformType = origPlatformType
		store.BaseClientPayload.UserAgent.Platform = origUAPlatform
		store.BaseClientPayload.WebInfo = origWebInfo
		store.DeviceProps.Version = origVersion
		store.BaseClientPayload.UserAgent.OsVersion = origOsVersion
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
	if got := store.BaseClientPayload.UserAgent.GetPlatform(); got != waWa6.ClientPayload_UserAgent_ANDROID {
		t.Fatalf("user agent platform = %v, want ANDROID", got)
	}
	if store.BaseClientPayload.WebInfo != nil {
		t.Fatalf("webInfo = %v, want nil for Android", store.BaseClientPayload.WebInfo)
	}
	if v := store.DeviceProps.Version; v.GetPrimary() != 10 || v.GetSecondary() != 15 || v.GetTertiary() != 7 {
		t.Fatalf("device props version = %v/%v/%v, want 10/15/7", v.GetPrimary(), v.GetSecondary(), v.GetTertiary())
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
