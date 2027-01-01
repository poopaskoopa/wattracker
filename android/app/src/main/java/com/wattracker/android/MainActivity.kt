package com.wattracker.android

import android.graphics.Color
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import com.wattracker.android.shell.RootScreen
import com.wattracker.android.ui.theme.WatTrackerTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        // Restore the solid dark post-launch theme before super.onCreate so the
        // API 30 launch_background drawable never lingers behind Compose content.
        setTheme(R.style.Theme_WatTracker)
        super.onCreate(savedInstanceState)
        enableEdgeToEdge(
            statusBarStyle = SystemBarStyle.dark(Color.TRANSPARENT),
            navigationBarStyle = SystemBarStyle.dark(Color.TRANSPARENT),
        )
        setContent {
            WatTrackerTheme {
                RootScreen()
            }
        }
    }
}
