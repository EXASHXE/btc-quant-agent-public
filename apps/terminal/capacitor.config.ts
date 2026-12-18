/**
 * Capacitor Android configuration for QUANT Terminal (INFRA-2).
 *
 * Kept dependency-free at typecheck time so offline `tsc --noEmit` succeeds
 * without requiring online `@capacitor/cli` installation.
 */

export interface CapacitorConfigShape {
  appId: string;
  appName: string;
  webDir: string;
  bundledWebRuntime?: boolean;
  server?: {
    androidScheme?: 'https' | 'http';
    hostname?: string;
    cleartext?: boolean;
    allowNavigation?: string[];
  };
  android?: {
    allowMixedContent?: boolean;
    captureInput?: boolean;
    webContentsDebuggingEnabled?: boolean;
  };
  plugins?: Record<string, Record<string, unknown>>;
}

const config: CapacitorConfigShape = {
  appId: 'com.quant.terminal',
  appName: 'QUANT Terminal',
  webDir: 'dist',
  bundledWebRuntime: false,
  server: {
    androidScheme: 'https',
    hostname: 'localhost',
    cleartext: false,
    allowNavigation: ['localhost', '127.0.0.1', '*.ts.net'],
  },
  android: {
    allowMixedContent: false,
    captureInput: true,
    webContentsDebuggingEnabled: false,
  },
  plugins: {
    PushNotifications: {
      presentationOptions: ['badge', 'sound', 'alert'],
    },
    LocalNotifications: {
      smallIcon: 'ic_stat_quant',
      iconColor: '#56C2A3',
    },
  },
};

export default config;
