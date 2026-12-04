// Standalone Agent gateway for deployments that run the controllers separately.
package main

import (
	"flag"
	"fmt"
	"os"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/runtime"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"

	api "github.com/VXAnvil/cluster-api-provider-vxnip/api/v1alpha1"
	"github.com/VXAnvil/cluster-api-provider-vxnip/internal/agent"
)

func run() error {
	address := flag.String("listen", "127.0.0.1:19443", "HTTPS listen address")
	cert := flag.String("cert", "", "TLS certificate")
	key := flag.String("key", "", "TLS private key")
	bundle := flag.String("bundle", "", "node installer bundle")
	namespace := flag.String("namespace", "default", "Agent Secret namespace")
	flag.Parse()
	if *cert == "" || *key == "" || *bundle == "" {
		return fmt.Errorf("--cert, --key and --bundle are required")
	}
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		return err
	}
	if err := api.SchemeBuilder.AddToScheme(scheme); err != nil {
		return err
	}
	api.AddInfrastructureToScheme(scheme)
	config, err := ctrl.GetConfig()
	if err != nil {
		return err
	}
	config.Timeout = 15 * time.Second
	c, err := client.New(config, client.Options{Scheme: scheme})
	if err != nil {
		return err
	}
	server := agent.Server{Client: c, Namespace: *namespace, Address: *address, CertFile: *cert, KeyFile: *key, InstallerBundle: *bundle}
	return server.Start(ctrl.SetupSignalHandler())
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, "Agent gateway:", err)
		os.Exit(1)
	}
}
